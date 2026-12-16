//! Long-running Python sidecar daemon manager.
//!
//! Bridges the Tauri plugin-shell `Receiver<CommandEvent>` event stream to a
//! multiplexed async request/response API: each public `request()` writes one
//! JSON line carrying a unique `request_id` to the daemon's stdin, registers a
//! per-request `oneshot` waiter, releases the mutex, and awaits its matching
//! response line from stdout.
//!
//! Concurrency: a short-lived `tokio::sync::Mutex` protects only stdin writes,
//! `request_id` allocation, and the `pending` waiter map — never the network
//! round-trip — so concurrent callers (e.g. high-concurrency `fetch_javdb`) run
//! in parallel across the Python sidecar's worker pool.
//!
//! Liveness (M9 Phase 8-A1, refined post-merge hotfix):
//! each `request()` is bounded by a per-command timeout. Most commands use
//! `DEFAULT_REQUEST_TIMEOUT_SECS`. `rd_send_magnet` is special: Real-Debrid
//! `addMagnet` + cache-wait can legitimately exceed 60s without anything
//! being wrong, and a premature kill can leave RD-side state without the
//! caller ever learning the torrent_id, so we extend its budget to
//! `cache_wait + RD_SEND_TIMEOUT_SLACK_SECS` (with `cache_wait` validated
//! on the Rust side before ever touching the sidecar — out-of-range
//! values are rejected, not clamped).
//!
//! On timeout, EOF, or any protocol-corruption error (parse failure,
//! unexpected `request_id`) the manager transitions to a permanent dead state
//! via `mark_dead`, waking all pending waiters with the error; every
//! subsequent call fails fast and the user must restart the app.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tauri::{async_runtime::Mutex, AppHandle, Runtime};
use tauri_plugin_shell::process::{Command, CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;
use tokio::sync::oneshot;

const PROTOCOL_VERSION: u32 = 1;

/// Default budget for sidecar requests with no command-specific override.
const DEFAULT_REQUEST_TIMEOUT_SECS: u64 = 60;

/// Padding added on top of `cache_wait` for `rd_send_magnet`. Covers RD
/// `addMagnet` round-trip, file-selection, post-select status poll, and
/// network jitter — anything past this is treated as a true hang.
const RD_SEND_TIMEOUT_SLACK_SECS: u64 = 90;

/// Hard ceiling on `cache_wait` accepted from the frontend. Keeps the
/// per-request budget bounded (300 + 90 = 390s max). Mirrors the
/// frontend `validateCacheWaitSeconds` ceiling.
pub(crate) const MAX_RD_CACHE_WAIT_SECS: u64 = 300;

/// Floor on `cache_wait`. Mirrors the frontend `validateCacheWaitSeconds`
/// floor — anything lower is almost certainly a frontend bug, not user
/// intent, and we'd rather refuse than start an RD round-trip we'll
/// likely abandon.
pub(crate) const MIN_RD_CACHE_WAIT_SECS: u64 = 5;

/// Default `cache_wait` when the frontend omits the field (matches the
/// frontend default in `app/src/App.svelte` settings init).
const DEFAULT_RD_CACHE_WAIT_SECS: u64 = 15;

pub struct SidecarManager {
    inner: Arc<Mutex<SidecarInner>>,
}

struct SidecarInner {
    child: Option<CommandChild>,
    pending: HashMap<String, oneshot::Sender<Result<Value, String>>>,
    request_counter: u64,
    dead: Option<String>,
}

impl SidecarInner {
    /// Best-effort kill child, persist failure reason, and fail all pending
    /// waiters immediately. Returns `reason` so callers can write
    /// `return Err(inner.mark_dead(...))` in one line.
    fn mark_dead(&mut self, reason: String) -> String {
        if let Some(child) = self.child.take() {
            let _ = child.kill();
        }
        self.dead = Some(reason.clone());
        for (_id, tx) in self.pending.drain() {
            let _ = tx.send(Err(reason.clone()));
        }
        reason
    }
}

/// Route one parsed stdout JSON response to its matching pending waiter.
/// Returns `false` if protocol corruption caused the sidecar to be marked dead.
fn dispatch_parsed_response(
    inner: &mut SidecarInner,
    parsed: Result<Value, serde_json::Error>,
) -> bool {
    let resp = match parsed {
        Ok(v) => v,
        Err(e) => {
            inner.mark_dead(format!("response parse failed: {e}"));
            return false;
        }
    };
    let resp_id = resp.get("request_id").and_then(|v| v.as_str());
    match resp_id.and_then(|id| inner.pending.remove(id)) {
        Some(tx) => {
            let _ = tx.send(Ok(resp));
            true
        }
        None => {
            inner.mark_dead(format!("unexpected request_id: {resp_id:?}"));
            false
        }
    }
}

/// Route one complete stdout JSON line to its matching pending waiter.
/// Returns `false` if protocol corruption caused the sidecar to be marked dead.
#[cfg(test)]
fn dispatch_stdout_line(inner: &mut SidecarInner, response_line: &str) -> bool {
    dispatch_parsed_response(inner, serde_json::from_str(response_line))
}

impl Drop for SidecarInner {
    fn drop(&mut self) {
        if let Some(child) = self.child.take() { let _ = child.kill(); }
    }
}

#[cfg(test)]
impl SidecarManager {
    /// A manager whose sidecar is already dead: every `request()` fails fast
    /// with `sidecar is dead: <reason>` and nothing is spawned. Lets command
    /// bodies be tested for whether they reach the sidecar at all.
    pub(crate) fn dead_for_tests(reason: &str) -> Self {
        Self {
            inner: Arc::new(Mutex::new(SidecarInner {
                child: None,
                pending: HashMap::new(),
                request_counter: 0,
                dead: Some(reason.to_string()),
            })),
        }
    }
}

fn timeout_error(cmd: &str, secs: u64) -> String {
    format!("sidecar request '{cmd}' timed out after {secs}s; restart the app to recover")
}

/// Per-command request timeout. `rd_send_magnet` is extended because RD
/// `addMagnet` + cache-wait can legitimately take cache_wait + a few
/// network round-trips. All other commands stay at the default budget.
///
/// Returns `Ok(timeout_secs)` on success or `Err(reason)` if the body
/// fails validation (only relevant for `rd_send_magnet`'s `cache_wait`).
/// On `Err`, the caller MUST NOT send the request to the sidecar — RD
/// side effects are real and we don't want to start one we can't bound.
fn timeout_for(cmd: &str, body: &Value) -> Result<u64, String> {
    if cmd != "rd_send_magnet" {
        return Ok(DEFAULT_REQUEST_TIMEOUT_SECS);
    }
    let cache_wait = match body.get("cache_wait") {
        None | Some(Value::Null) => DEFAULT_RD_CACHE_WAIT_SECS,
        Some(Value::Number(n)) => {
            // u64 conversion only succeeds for non-negative integers.
            // Floats (`5.5`), negatives, and >u64::MAX all fall through.
            n.as_u64().ok_or_else(|| {
                format!("rd_send_magnet: cache_wait must be a non-negative integer, got {n}")
            })?
        }
        Some(other) => {
            return Err(format!(
                "rd_send_magnet: cache_wait must be a non-negative integer, got {other}"
            ));
        }
    };
    if cache_wait < MIN_RD_CACHE_WAIT_SECS {
        return Err(format!(
            "rd_send_magnet: cache_wait={cache_wait} below floor {MIN_RD_CACHE_WAIT_SECS}s"
        ));
    }
    if cache_wait > MAX_RD_CACHE_WAIT_SECS {
        return Err(format!(
            "rd_send_magnet: cache_wait={cache_wait} above ceiling {MAX_RD_CACHE_WAIT_SECS}s"
        ));
    }
    Ok(cache_wait + RD_SEND_TIMEOUT_SLACK_SECS)
}

/// Env var `app_logging._candidate_log_dirs()` reads first. Must stay
/// byte-identical to the Python side.
const LOG_DIR_ENV: &str = "JAVDB_LOG_DIR";

/// Environment for the spawned sidecar, derived from the handshake `paths`.
///
/// The sidecar configures logging before it reads the handshake (see the
/// sidecar.py module docstring), so `paths.log_dir` only reaches
/// `app_logging` through `JAVDB_LOG_DIR`. Without it, Windows worked only
/// because `%LOCALAPPDATA%` happened to equal `PathManager.log_dir`, and
/// Linux fell back to console-only.
///
/// A missing, non-string or whitespace-only `log_dir` yields no entry, so the
/// sidecar keeps its own fallback chain. Otherwise the value is forwarded
/// as-is: `app_logging` already `.strip()`s `JAVDB_LOG_DIR`, and keeping that
/// rule on one side avoids two copies drifting apart.
fn sidecar_env(paths: &Value) -> Vec<(&'static str, String)> {
    #[allow(unused_mut)]
    let mut env = paths
        .get("log_dir")
        .and_then(Value::as_str)
        .filter(|dir| !dir.trim().is_empty())
        .map(|dir| vec![(LOG_DIR_ENV, dir.to_string())])
        .unwrap_or_default();

    #[cfg(debug_assertions)]
    {
        for key in [
            "JAVDB_TEST_P115_QRCODE_BASE",
            "JAVDB_TEST_P115_PASSPORT_BASE",
            "JAVDB_TEST_P115_OFFLINE_BASE",
            "JAVDB_TEST_RD_API_BASE",
            "JAVDB_TEST_JAVDB_BASE",
            "JAVDB_TEST_SEHUATANG_BASE",
        ] {
            if let Ok(val) = std::env::var(key) {
                if !val.trim().is_empty() {
                    env.push((key, val));
                }
            }
        }
    }

    env
}

#[cfg(debug_assertions)]
fn resolve_e2e_python_sidecar(
    python_opt: Option<&str>,
    script_opt: Option<&str>,
) -> Option<(String, String)> {
    let py = python_opt?.trim();
    let script = script_opt?.trim();
    if py.is_empty() || script.is_empty() {
        return None;
    }
    if std::path::Path::new(py).is_file() && std::path::Path::new(script).is_file() {
        return Some((py.to_string(), script.to_string()));
    }
    None
}

/// Resolve the bundled sidecar and attach its environment. Kept apart from
/// `spawn_and_handshake` so tests can inspect the exact command that would be
/// spawned without spawning it. `pub` only so tests/sidecar_command.rs can
/// reach it (re-exported `#[doc(hidden)]` from lib.rs); see the note there.
pub fn sidecar_command<R: Runtime>(
    app: &AppHandle<R>,
    paths: &Value,
) -> Result<Command, String> {
    #[cfg(debug_assertions)]
    {
        let py = std::env::var("JAVDB_E2E_PYTHON").ok();
        let script = std::env::var("JAVDB_E2E_SIDECAR_SCRIPT").ok();
        if let Some((py_path, script_path)) =
            resolve_e2e_python_sidecar(py.as_deref(), script.as_deref())
        {
            return Ok(app
                .shell()
                .command(&py_path)
                .args([script_path.as_str(), "--daemon"])
                .envs(sidecar_env(paths)));
        }
    }

    Ok(app
        .shell()
        .sidecar("sidecar")
        .map_err(|e| format!("sidecar resolve failed: {e}"))?
        .envs(sidecar_env(paths)))
}

/// Find the next `\n`-terminated line starting at `start` in `buffer`.
/// Returns `Some((line_end, next_start))` where `buffer[start..line_end]`
/// excludes any trailing `\r?\n` and `next_start` is the byte after `\n`.
fn next_line_bounds(buffer: &[u8], start: usize) -> Option<(usize, usize)> {
    let rel = buffer[start..].iter().position(|b| *b == b'\n')?;
    let nl = start + rel;
    let line_end = if nl > start && buffer[nl - 1] == b'\r' {
        nl - 1
    } else {
        nl
    };
    Some((line_end, nl + 1))
}

/// Drain one `\n`-terminated line from `buffer`, stripping the trailing
/// `\n` and any preceding `\r`. Returns `None` when no newline is present.
#[cfg(test)]
fn drain_line(buffer: &mut Vec<u8>) -> Option<String> {
    let (line_end, next_start) = next_line_bounds(buffer, 0)?;
    let line = String::from_utf8_lossy(&buffer[..line_end]).into_owned();
    buffer.drain(..next_start);
    Some(line)
}

impl SidecarManager {
    /// Spawn the bundled `sidecar` binary, complete `hello` + `handshake`,
    /// and return a manager ready to serve requests.
    pub async fn spawn_and_handshake(
        app: &AppHandle,
        cookies: String,
        rd_token: Option<String>,
        p115_cookies: Option<String>,
        sehuatang_cookies: Option<String>,
        settings: Value,
        paths: Value,
    ) -> Result<Self, String> {
        let (mut rx, child) = sidecar_command(app, &paths)?
            .spawn()
            .map_err(|e| format!("sidecar spawn failed: {e}"))?;

        let inner = Arc::new(Mutex::new(SidecarInner {
            child: Some(child),
            pending: HashMap::new(),
            request_counter: 0,
            dead: None,
        }));

        // Background task: drain stdout chunks, assemble newline-delimited
        // JSON lines, and resolve each waiting `oneshot` by `request_id`.
        let reader_inner = Arc::clone(&inner);
        tauri::async_runtime::spawn(async move {
            let mut buffer: Vec<u8> = Vec::with_capacity(64 * 1024);
            while let Some(event) = rx.recv().await {
                match event {
                    CommandEvent::Stdout(bytes) => {
                        buffer.extend_from_slice(&bytes);
                        let mut start = 0;
                        while let Some((line_end, next_start)) = next_line_bounds(&buffer, start) {
                            // Parse JSON outside the mutex so large payloads do not
                            // block concurrent `request()` stdin writes.
                            let line = String::from_utf8_lossy(&buffer[start..line_end]);
                            let parsed = serde_json::from_str::<Value>(line.as_ref());
                            start = next_start;
                            let mut guard = reader_inner.lock().await;
                            if !dispatch_parsed_response(&mut guard, parsed) {
                                return;
                            }
                        }
                        if start == buffer.len() {
                            buffer.clear();
                        } else if start > 0 {
                            buffer.drain(..start);
                        }
                    }
                    CommandEvent::Stderr(_) => {
                        // Per spec §5.3 stderr never carries cookies / token /
                        // full magnet, and is never forwarded to the frontend.
                    }
                    CommandEvent::Terminated(_) => break,
                    _ => {}
                }
            }
            let mut guard = reader_inner.lock().await;
            if guard.dead.is_none() {
                guard.mark_dead("sidecar closed before response".to_string());
            }
        });

        let manager = Self { inner };

        // hello
        let hello = manager
            .request("hello", json!({ "protocol_version": PROTOCOL_VERSION }))
            .await?;
        require_ok(&hello, "hello")?;

        // handshake
        let handshake_body = json!({
            "cookies": cookies,
            "rd_token": rd_token,
            "p115_cookies": p115_cookies,
            "sehuatang_cookies": sehuatang_cookies,
            "settings": settings,
            "paths": paths,
        });
        let handshake = manager.request("handshake", handshake_body).await?;
        require_ok(&handshake, "handshake")?;

        Ok(manager)
    }

    /// Send one JSON-line request, await its `request_id`-matched response.
    /// Does not hold the mutex during the sidecar round-trip so concurrent
    /// callers execute in parallel.
    pub async fn request(&self, cmd: &str, body: Value) -> Result<Value, String> {
        // Compute the per-command timeout BEFORE acquiring the lock or
        // sending anything to the sidecar. If validation fails we must
        // not send the request — RD side effects are real (a torrent
        // could be added without the caller getting back the id).
        let timeout_secs = timeout_for(cmd, &body)?;

        let (req_id, rx) = {
            let mut inner = self.inner.lock().await;
            if let Some(reason) = &inner.dead {
                return Err(format!("sidecar is dead: {reason}"));
            }
            inner.request_counter += 1;
            let req_id = format!("r-{}", inner.request_counter);

            let mut obj = match body {
                Value::Object(map) => map,
                Value::Null => Default::default(),
                other => return Err(format!("request body must be a JSON object or null, got {other}")),
            };
            obj.insert("cmd".to_string(), Value::String(cmd.to_string()));
            obj.insert("request_id".to_string(), Value::String(req_id.clone()));

            let mut bytes = serde_json::to_vec(&obj)
                .map_err(|e| format!("serialize failed: {e}"))?;
            bytes.push(b'\n');

            let (tx, rx) = oneshot::channel();
            // Register before writing stdin so an immediate response cannot beat insertion.
            inner.pending.insert(req_id.clone(), tx);

            let write_result = match inner.child.as_mut() {
                Some(child) => child.write(&bytes),
                None => {
                    inner.pending.remove(&req_id);
                    return Err(inner.mark_dead("child handle missing".to_string()));
                }
            };
            if let Err(e) = write_result {
                inner.pending.remove(&req_id);
                return Err(inner.mark_dead(format!("stdin write failed: {e}")));
            }
            (req_id, rx)
        };

        // Any terminal failure here is treated as protocol-corruption: kill
        // the child and fail all in-flight waiters fast.
        match tokio::time::timeout(Duration::from_secs(timeout_secs), rx).await {
            Err(_elapsed) => {
                let mut inner = self.inner.lock().await;
                inner.pending.remove(&req_id);
                Err(inner.mark_dead(timeout_error(cmd, timeout_secs)))
            }
            Ok(Ok(Ok(resp))) => Ok(resp),
            Ok(Ok(Err(reason))) => Err(reason),
            Ok(Err(_closed)) => {
                let inner = self.inner.lock().await;
                let reason = inner
                    .dead
                    .clone()
                    .unwrap_or_else(|| "sidecar closed before response".to_string());
                Err(reason)
            }
        }
    }
}

fn error_message(resp: &Value) -> Option<&str> {
    resp.get("error")
        .and_then(|e| e.get("message"))
        .and_then(|m| m.as_str())
}

/// Returns `Ok(())` if `resp.ok == true`, else an error formatted as
/// `"sidecar {what} failed: {msg}"` where `msg` is `error.message` or
/// `"{what} failed"` as a fallback.
fn require_ok(resp: &Value, what: &str) -> Result<(), String> {
    if resp.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        return Ok(());
    }
    match error_message(resp) {
        Some(msg) => Err(format!("sidecar {what} failed: {msg}")),
        None => Err(format!("sidecar {what} failed: {what} failed")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mark_dead_records_reason_and_is_idempotent() {
        let mut inner = SidecarInner {
            child: None, // can't construct a real CommandChild in unit test
            pending: HashMap::new(),
            request_counter: 0,
            dead: None,
        };
        let returned = inner.mark_dead("boom".to_string());
        assert_eq!(returned, "boom");
        assert_eq!(inner.dead.as_deref(), Some("boom"));
        // Idempotency: second call overwrites with new reason.
        let returned2 = inner.mark_dead("again".to_string());
        assert_eq!(returned2, "again");
        assert_eq!(inner.dead.as_deref(), Some("again"));
    }

    #[test]
    fn dispatch_stdout_line_routes_out_of_order_multiplexed_responses() {
        let mut inner = SidecarInner {
            child: None,
            pending: HashMap::new(),
            request_counter: 2,
            dead: None,
        };
        let (tx1, mut rx1) = oneshot::channel();
        let (tx2, mut rx2) = oneshot::channel();
        inner.pending.insert("r-1".to_string(), tx1);
        inner.pending.insert("r-2".to_string(), tx2);

        // r-2 completes before r-1 (concurrent out-of-order reply)
        assert!(dispatch_stdout_line(&mut inner, r#"{"ok":true,"request_id":"r-2","v":2}"#));
        assert!(dispatch_stdout_line(&mut inner, r#"{"ok":true,"request_id":"r-1","v":1}"#));
        assert!(inner.pending.is_empty());
        assert!(inner.dead.is_none());
        assert_eq!(rx2.try_recv().unwrap().unwrap()["v"], json!(2));
        assert_eq!(rx1.try_recv().unwrap().unwrap()["v"], json!(1));
    }

    #[test]
    fn dispatch_stdout_line_corrupt_json_marks_dead_and_fails_all_waiters() {
        let mut inner = SidecarInner {
            child: None,
            pending: HashMap::new(),
            request_counter: 2,
            dead: None,
        };
        let (tx1, mut rx1) = oneshot::channel();
        let (tx2, mut rx2) = oneshot::channel();
        inner.pending.insert("r-1".to_string(), tx1);
        inner.pending.insert("r-2".to_string(), tx2);

        assert!(!dispatch_stdout_line(&mut inner, "not-json"));
        assert!(inner.dead.as_deref().unwrap().contains("response parse failed"));
        assert!(inner.pending.is_empty());
        assert!(rx1.try_recv().unwrap().is_err());
        assert!(rx2.try_recv().unwrap().is_err());
    }

    #[test]
    fn dispatch_stdout_line_unknown_request_id_marks_dead_and_fails_all_waiters() {
        let mut inner = SidecarInner {
            child: None,
            pending: HashMap::new(),
            request_counter: 1,
            dead: None,
        };
        let (tx1, mut rx1) = oneshot::channel();
        inner.pending.insert("r-1".to_string(), tx1);

        assert!(!dispatch_stdout_line(&mut inner, r#"{"ok":true,"request_id":"r-999"}"#));
        assert!(inner.dead.as_deref().unwrap().contains("unexpected request_id"));
        assert!(inner.pending.is_empty());
        assert!(rx1.try_recv().unwrap().is_err());
    }

    #[tokio::test]
    async fn multiplexed_chunked_stdout_resolves_concurrent_waiters_out_of_order() {
        let inner = Arc::new(Mutex::new(SidecarInner {
            child: None,
            pending: HashMap::new(),
            request_counter: 0,
            dead: None,
        }));

        // Register 8 concurrent async waiters
        let mut handles = Vec::new();
        for i in 1..=8u64 {
            let req_id = format!("r-{i}");
            let (tx, rx) = oneshot::channel();
            {
                let mut guard = inner.lock().await;
                guard.pending.insert(req_id, tx);
            }
            handles.push(tokio::spawn(async move {
                let resp = rx.await.expect("oneshot not dropped").expect("ok resp");
                (i, resp["idx"].as_u64().unwrap())
            }));
        }

        // Feed reverse-ordered JSON lines split arbitrarily across byte chunks
        // (including CRLF and mid-token splits) through drain_line + dispatch_stdout_line.
        let mut wire = Vec::new();
        for i in (1..=8u64).rev() {
            wire.extend_from_slice(
                format!(r#"{{"ok":true,"request_id":"r-{i}","idx":{i}}}"#).as_bytes(),
            );
            if i % 2 == 0 {
                wire.extend_from_slice(b"\r\n");
            } else {
                wire.push(b'\n');
            }
        }

        let mut buf = Vec::new();
        for chunk in wire.chunks(11) {
            buf.extend_from_slice(chunk);
            while let Some(line) = drain_line(&mut buf) {
                let mut guard = inner.lock().await;
                assert!(dispatch_stdout_line(&mut guard, &line));
            }
        }
        assert!(buf.is_empty());

        for h in handles {
            let (expected, actual) = h.await.unwrap();
            assert_eq!(actual, expected);
        }
        let guard = inner.lock().await;
        assert!(guard.pending.is_empty());
        assert!(guard.dead.is_none());
    }

    #[tokio::test]
    async fn mark_dead_wakes_all_concurrent_async_waiters_immediately() {
        let inner = Arc::new(Mutex::new(SidecarInner {
            child: None,
            pending: HashMap::new(),
            request_counter: 0,
            dead: None,
        }));

        let mut handles = Vec::new();
        for i in 1..=6u64 {
            let (tx, rx) = oneshot::channel();
            inner.lock().await.pending.insert(format!("r-{i}"), tx);
            handles.push(tokio::spawn(async move { rx.await.unwrap() }));
        }

        {
            let mut guard = inner.lock().await;
            guard.mark_dead("sidecar closed before response".to_string());
        }

        for h in handles {
            let err = h.await.unwrap().unwrap_err();
            assert_eq!(err, "sidecar closed before response");
        }
    }

    #[test]
    fn require_ok_propagates_err_on_error_envelope() {
        let err_resp = json!({
            "ok": false,
            "request_id": "r-1",
            "error": {
                "code": "bad_request",
                "message": "forget_magnets failed: invalid handle_ids",
                "internal": ""
            }
        });
        let res = require_ok(&err_resp, "forget_magnets");
        assert!(res.is_err());
        let err_msg = res.unwrap_err();
        assert!(err_msg.contains("forget_magnets failed"), "got: {err_msg}");
    }

    #[test]
    fn timeout_error_names_the_command_and_actual_secs() {
        let msg = timeout_error("rd_send_magnet", 105);
        assert!(msg.contains("rd_send_magnet"), "got: {msg}");
        assert!(msg.contains("105s"), "got: {msg}");
        assert!(msg.contains("restart the app"), "got: {msg}");
    }

    #[test]
    fn timeout_for_normal_command_uses_default() {
        for cmd in ["hello", "handshake", "fetch_javdb", "rd_user", "rd_check_pending"] {
            assert_eq!(timeout_for(cmd, &Value::Null).unwrap(), 60, "cmd={cmd}");
            assert_eq!(timeout_for(cmd, &json!({})).unwrap(), 60, "cmd={cmd}");
            // body fields on non-rd_send_magnet commands are ignored
            assert_eq!(
                timeout_for(cmd, &json!({"cache_wait": 200})).unwrap(),
                60,
                "cmd={cmd}",
            );
        }
    }

    #[test]
    fn timeout_for_rd_send_magnet_missing_cache_wait_uses_default_15() {
        // 15 (default) + 90 (slack) = 105
        assert_eq!(timeout_for("rd_send_magnet", &Value::Null).unwrap(), 105);
        assert_eq!(timeout_for("rd_send_magnet", &json!({})).unwrap(), 105);
        assert_eq!(
            timeout_for("rd_send_magnet", &json!({"cache_wait": null})).unwrap(),
            105,
        );
    }

    #[test]
    fn timeout_for_rd_send_magnet_at_ceiling() {
        // 300 (ceiling) + 90 (slack) = 390
        assert_eq!(
            timeout_for("rd_send_magnet", &json!({"cache_wait": 300})).unwrap(),
            390,
        );
    }

    #[test]
    fn timeout_for_rd_send_magnet_above_ceiling_errors() {
        let err = timeout_for("rd_send_magnet", &json!({"cache_wait": 301})).unwrap_err();
        assert!(err.contains("301"), "got: {err}");
        assert!(err.contains("ceiling"), "got: {err}");
    }

    #[test]
    fn timeout_for_rd_send_magnet_non_integer_errors() {
        for bad in [json!(15.5), json!("15"), json!(true), json!([15]), json!(-1)] {
            let err = timeout_for("rd_send_magnet", &json!({"cache_wait": bad}))
                .unwrap_err();
            assert!(
                err.contains("non-negative integer"),
                "for {bad}: got: {err}",
            );
        }
    }

    #[test]
    fn timeout_for_rd_send_magnet_below_floor_errors() {
        let err = timeout_for("rd_send_magnet", &json!({"cache_wait": 4})).unwrap_err();
        assert!(err.contains("4"), "got: {err}");
        assert!(err.contains("floor"), "got: {err}");
    }

    // The env name is spelled out instead of using LOG_DIR_ENV so a typo in
    // the constant fails here rather than silently sending logs nowhere.
    #[test]
    fn sidecar_env_forwards_log_dir_as_javdb_log_dir() {
        let paths = json!({"data_dir": "/tmp/data", "log_dir": "/tmp/logs"});
        assert_eq!(
            sidecar_env(&paths),
            vec![("JAVDB_LOG_DIR", "/tmp/logs".to_string())],
        );
    }

    // Trimming belongs to app_logging (it strips JAVDB_LOG_DIR); Rust must
    // not grow a second, divergent copy of that rule.
    #[test]
    fn sidecar_env_leaves_trimming_to_the_sidecar() {
        let paths = json!({"log_dir": " /tmp/logs "});
        assert_eq!(
            sidecar_env(&paths),
            vec![("JAVDB_LOG_DIR", " /tmp/logs ".to_string())],
        );
    }

    #[test]
    fn sidecar_env_is_empty_without_a_usable_log_dir() {
        for paths in [
            Value::Null,
            json!({}),
            json!({"data_dir": "/tmp/data"}),
            json!({"log_dir": ""}),
            json!({"log_dir": "   "}),
            json!({"log_dir": 123}),
            json!({"log_dir": null}),
        ] {
            assert!(sidecar_env(&paths).is_empty(), "for {paths}");
        }
    }

    #[test]
    fn next_line_bounds_scans_consecutive_lines_and_partial_tail() {
        let buf = b"{\"a\":1}\r\n\n{\"b\":2}\n{\"partial\":";
        let (e1, s1) = next_line_bounds(buf, 0).expect("line 1");
        assert_eq!(&buf[0..e1], br#"{"a":1}"#);

        let (e2, s2) = next_line_bounds(buf, s1).expect("empty line 2");
        assert_eq!(&buf[s1..e2], b"");

        let (e3, s3) = next_line_bounds(buf, s2).expect("line 3");
        assert_eq!(&buf[s2..e3], br#"{"b":2}"#);

        assert!(next_line_bounds(buf, s3).is_none());
    }

    #[test]
    fn next_line_bounds_handles_leading_crlf_and_standalone_cr() {
        let buf = b"\r\nabc\rdef\n";
        let (e1, s1) = next_line_bounds(buf, 0).expect("leading crlf");
        assert_eq!(&buf[0..e1], b"");
        let (e2, s2) = next_line_bounds(buf, s1).expect("standalone cr preserved");
        assert_eq!(&buf[s1..e2], b"abc\rdef");
        assert_eq!(s2, buf.len());
    }

    #[test]
    fn dispatch_stdout_line_missing_or_non_string_request_id_marks_dead() {
        for line in [r#"{"ok":true}"#, r#"{"ok":true,"request_id":123}"#] {
            let mut inner = SidecarInner {
                child: None,
                pending: HashMap::new(),
                request_counter: 1,
                dead: None,
            };
            let (tx, mut rx) = oneshot::channel();
            inner.pending.insert("r-1".to_string(), tx);

            assert!(!dispatch_stdout_line(&mut inner, line));
            assert!(inner.dead.as_deref().unwrap().contains("unexpected request_id: None"));
            assert!(rx.try_recv().unwrap().is_err());
        }
    }

    #[test]
    fn require_ok_and_error_message_cover_success_fallback_and_non_bool() {
        assert!(require_ok(&json!({"ok": true}), "hello").is_ok());

        let fallback = require_ok(&json!({"ok": false}), "handshake").unwrap_err();
        assert_eq!(fallback, "sidecar handshake failed: handshake failed");

        let non_bool = require_ok(&json!({"ok": "true"}), "ping").unwrap_err();
        assert_eq!(non_bool, "sidecar ping failed: ping failed");

        assert_eq!(error_message(&json!({})), None);
        assert_eq!(error_message(&json!({"error": "str"})), None);
        assert_eq!(error_message(&json!({"error": {"message": 123}})), None);
        assert_eq!(
            error_message(&json!({"error": {"message": "boom"}})),
            Some("boom")
        );
    }

    #[tokio::test]
    async fn request_validates_timeout_before_dead_check_and_rejects_when_dead() {
        let sidecar = SidecarManager::dead_for_tests("test down");
        let bad_wait = sidecar
            .request("rd_send_magnet", json!({"cache_wait": 1}))
            .await
            .unwrap_err();
        assert!(bad_wait.contains("below floor"), "got: {bad_wait}");

        let dead_err = sidecar.request("ping", Value::Null).await.unwrap_err();
        assert_eq!(dead_err, "sidecar is dead: test down");
    }

    #[test]
    fn timeout_for_all_p115_commands_uses_default_60s() {
        for cmd in [
            "p115_qr_start",
            "p115_qr_poll",
            "p115_qr_exchange",
            "p115_set_cookies",
            "p115_check_session",
            "p115_register_ed2k",
            "p115_forget_ed2k",
            "p115_add_offline",
            "p115_task_list",
        ] {
            assert_eq!(
                timeout_for(cmd, &json!({})).unwrap(),
                DEFAULT_REQUEST_TIMEOUT_SECS,
                "cmd={cmd}"
            );
        }
    }

    #[test]
    fn timeout_for_fetch_sehuatang_uses_default_60s() {
        assert_eq!(
            timeout_for("fetch_sehuatang", &json!({})).unwrap(),
            DEFAULT_REQUEST_TIMEOUT_SECS
        );
    }

    // sidecar_command's wiring tests live in tests/sidecar_command.rs: they
    // build a mock App, which needs the Common Controls v6 manifest that only
    // integration-test executables get (see build.rs).

    #[cfg(debug_assertions)]
    #[test]
    fn resolve_e2e_python_sidecar_requires_both_existing_files() {
        assert!(resolve_e2e_python_sidecar(None, None).is_none());
        assert!(resolve_e2e_python_sidecar(Some(""), Some("")).is_none());
        assert!(resolve_e2e_python_sidecar(Some("Cargo.toml"), None).is_none());
        assert!(resolve_e2e_python_sidecar(Some("no_such_py"), Some("Cargo.toml")).is_none());

        // Use two real files inside the crate dir for a deterministic positive check.
        let manifest_dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        let f1 = manifest_dir.join("Cargo.toml");
        let f2 = manifest_dir.join("build.rs");
        let resolved = resolve_e2e_python_sidecar(
            f1.to_str(),
            f2.to_str(),
        );
        assert_eq!(
            resolved,
            Some((f1.to_string_lossy().into_owned(), f2.to_string_lossy().into_owned())),
        );
    }
}
