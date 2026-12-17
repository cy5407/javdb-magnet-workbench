//! Tauri commands for the M3 debug pane.
//!
//! Sensitive data (full magnets) never crosses back into Rust long-lived
//! state or frontend payloads:
//!   - `fetch_javdb` returns redacted magnets + handle_id
//!   - `copy_magnet`/`copy_magnets_bulk` resolve full magnets via the
//!     sidecar, write to OS clipboard, and drop the local string before
//!     returning
//!   - The frontend receives only counts / status, never the magnet text
//!
//! Clipboard policy (M6 follow-up): all clipboard writes funnel through
//! Rust commands. The frontend never invokes `tauri-plugin-clipboard-manager`
//! directly. RD direct links (non-secret, but routed through Rust for
//! consistency with magnets) go through `copy_rd_links_bulk`.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use tauri::{AppHandle, Manager, State};
use tauri_plugin_clipboard_manager::ClipboardExt;
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_store::StoreExt;

use crate::download_manager::DownloadManager;
use crate::download_store::{DownloadEnqueueInput, DownloadItem};
use crate::legacy_import::{self, LegacyImportPreview, LegacyImportReport};
use crate::path_manager::PathManager;
#[cfg(test)]
use crate::pending;
use crate::pending::{PendingEntry, PendingStore};
use crate::secret_store;
use crate::sidecar_manager::SidecarManager;

#[tauri::command]
pub async fn sidecar_ping(sidecar: State<'_, SidecarManager>) -> Result<Value, String> {
    sidecar.request("ping", Value::Null).await
}

fn parse_fetch_response(mut resp: Value) -> Result<Value, String> {
    if !resp.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        let msg = resp
            .get("error")
            .and_then(|e| e.get("message"))
            .and_then(|m| m.as_str())
            .unwrap_or("unknown error");
        return Err(msg.to_string());
    }
    Ok(resp.get_mut("result").map(Value::take).unwrap_or(Value::Null))
}

fn parse_fetch_javdb_response(resp: Value) -> Result<Value, String> {
    parse_fetch_response(resp)
}

fn parse_fetch_sehuatang_response(resp: Value) -> Result<Value, String> {
    parse_fetch_response(resp)
}

#[tauri::command]
pub async fn fetch_javdb(
    sidecar: State<'_, SidecarManager>,
    url: String,
    batch_id: String,
) -> Result<Value, String> {
    let resp = sidecar
        .request("fetch_javdb", json!({ "url": url, "batch_id": batch_id }))
        .await?;
    parse_fetch_javdb_response(resp)
}

#[tauri::command]
pub async fn fetch_sehuatang(
    sidecar: State<'_, SidecarManager>,
    url: String,
    batch_id: String,
) -> Result<Value, String> {
    let resp = sidecar
        .request("fetch_sehuatang", json!({ "url": url, "batch_id": batch_id }))
        .await?;
    parse_fetch_sehuatang_response(resp)
}

pub(crate) fn extract_resolved_magnet(mut resp: Value) -> Result<String, String> {
    ensure_ok(&resp)?;
    match resp.get_mut("magnet").map(Value::take) {
        Some(Value::String(s)) => Ok(s),
        _ => Err("response missing magnet field".to_string()),
    }
}

#[tauri::command]
pub async fn copy_magnet(
    app: AppHandle,
    sidecar: State<'_, SidecarManager>,
    handle_id: String,
) -> Result<(), String> {
    let resp = sidecar
        .request("resolve_magnet", json!({ "handle_id": handle_id }))
        .await?;
    let magnet = extract_resolved_magnet(resp)?;
    app.clipboard()
        .write_text(magnet)
        .map_err(|e| e.to_string())?;
    // The local `magnet` String drops here; never returned to the frontend
    // and never logged at any layer.
    Ok(())
}

#[derive(Serialize)]
pub struct CopyBulkResult {
    pub copied: usize,
    pub unknown: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RegisteredMagnet {
    pub handle_id: String,
    pub magnet_redacted: String,
    /// Display name extracted from the magnet's `dn=` parameter
    /// (e.g. "[javdb.com]SNOS-192"). Empty when the magnet had no
    /// `dn=`. Used by the frontend to populate `MagnetRow.name` so
    /// the paste-magnet flow can show per-row JAV codes instead of
    /// falling back to the synthetic group code "(直接貼上 N)".
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub deduped: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct RegisterMagnetsResult {
    pub registered: Vec<RegisteredMagnet>,
    pub invalid: Vec<String>,
}

/// Register raw magnet URIs into the sidecar's handle table. The frontend
/// uses this for the "paste magnet → send to RD" path (no JavDB scrape
/// involved). Returns one redacted handle per input magnet plus a list of
/// inputs that didn't start with `magnet:`.
///
/// Full magnet text only crosses the IPC boundary in the inbound direction;
/// nothing in the response carries a complete magnet URI.
fn parse_register_magnets_response(mut resp: Value) -> Result<RegisterMagnetsResult, String> {
    ensure_ok(&resp)?;

    let registered: Vec<RegisteredMagnet> = match resp.get_mut("registered").map(Value::take) {
        Some(v) => serde_json::from_value(v).map_err(|e| e.to_string())?,
        None => Vec::new(),
    };
    let invalid: Vec<String> = match resp.get_mut("invalid").map(Value::take) {
        Some(v) => serde_json::from_value(v).map_err(|e| e.to_string())?,
        None => Vec::new(),
    };

    Ok(RegisterMagnetsResult { registered, invalid })
}

#[tauri::command]
pub async fn register_magnets(
    sidecar: State<'_, SidecarManager>,
    magnets: Vec<String>,
) -> Result<RegisterMagnetsResult, String> {
    let resp = sidecar
        .request("register_magnets", json!({ "magnets": magnets }))
        .await?;
    parse_register_magnets_response(resp)
}

fn parse_forget_magnets_response(resp: &Value) -> Result<u64, String> {
    ensure_ok(resp)?;
    Ok(resp.get("forgot").and_then(|n| n.as_u64()).unwrap_or(0))
}

/// Drop the sidecar's magnet handle table for the given ids (or all of
/// them when called with `None`). Used when the UI clears the result tree
/// so the sidecar doesn't pile up stale handles for entries the frontend
/// can never address again.
#[tauri::command]
pub async fn forget_magnets(
    sidecar: State<'_, SidecarManager>,
    handle_ids: Option<Vec<String>>,
) -> Result<u64, String> {
    let payload = match handle_ids {
        Some(ids) => json!({ "handle_ids": ids }),
        None => Value::Null,
    };
    let resp = sidecar.request("forget_magnets", payload).await?;
    parse_forget_magnets_response(&resp)
}

#[tauri::command]
pub async fn copy_magnets_bulk(
    app: AppHandle,
    sidecar: State<'_, SidecarManager>,
    handle_ids: Vec<String>,
) -> Result<CopyBulkResult, String> {
    let resp = sidecar
        .request("resolve_magnets", json!({ "handle_ids": handle_ids }))
        .await?;
    let (lines, unknown) = resolved_magnets_from_response(&resp)?;
    let copied = lines.len();

    if !lines.is_empty() {
        let joined = lines.join("\n");
        app.clipboard()
            .write_text(joined)
            .map_err(|e| e.to_string())?;
    }
    // `lines` and `joined` drop here; never returned, never logged.

    Ok(CopyBulkResult { copied, unknown })
}

pub(crate) fn resolved_magnets_from_response(resp: &Value) -> Result<(Vec<String>, usize), String> {
    ensure_ok(resp)?;
    let magnets_arr = resp
        .get("magnets")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let unknown_len = resp
        .get("unknown")
        .and_then(Value::as_array)
        .map_or(0, Vec::len);

    let mut malformed = 0usize;
    let lines: Vec<String> = magnets_arr
        .iter()
        .filter_map(|m| match m.get("magnet").and_then(|s| s.as_str()) {
            Some(s) if !s.trim().is_empty() => Some(String::from(s)),
            _ => {
                malformed += 1;
                None
            }
        })
        .collect();
    Ok((lines, unknown_len + malformed))
}

/// Result of `copy_rd_links_bulk`. Only `copied` is exposed — Rust filters
/// out empty/whitespace-only entries silently so callers see the post-filter
/// count, which is what the UI status message wants.
#[derive(Serialize)]
pub struct CopyRdLinksBulkResult {
    pub copied: usize,
}

/// Write a batch of Real-Debrid direct-download URLs to the OS clipboard,
/// one per line. Mirrors `copy_magnets_bulk` so the frontend never needs
/// to import `tauri-plugin-clipboard-manager` directly. RD direct links
/// are not secrets (the frontend already holds them in `RdSendProgress`),
/// but routing through Rust keeps the capability surface minimal and the
/// "frontend doesn't touch clipboard plugins" invariant intact.
///
/// Empty input is a no-op: returns `copied = 0` without error so the UI
/// can present a "nothing to copy" message uniformly. Links are NOT logged.
pub(crate) fn prepare_rd_links_clipboard(links: &[String]) -> Option<(String, usize)> {
    let filtered: Vec<&str> = links
        .iter()
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .collect();
    if filtered.is_empty() {
        return None;
    }
    Some((filtered.join("\n"), filtered.len()))
}

#[tauri::command]
pub async fn copy_rd_links_bulk(
    app: AppHandle,
    links: Vec<String>,
) -> Result<CopyRdLinksBulkResult, String> {
    let Some((joined, copied)) = prepare_rd_links_clipboard(&links) else {
        return Ok(CopyRdLinksBulkResult { copied: 0 });
    };
    app.clipboard()
        .write_text(joined)
        .map_err(|e| e.to_string())?;
    // `joined` drops here.
    Ok(CopyRdLinksBulkResult { copied })
}

// ===========================================================================
// M5: Real-Debrid commands
//
// Token storage:
//   - The token lives in the OS credential store (see secret_store.rs).
//   - rd_save_token writes the credential AND pushes it to the sidecar via
//     rd_set_token, so a sidecar restart isn't required.
//   - The frontend never gets the token back; it only sees rd_has_token's
//     boolean and rd_check_user's account snapshot.
//
// Pending state:
//   - <data_dir>/pending_torrents.json (see pending.rs).
//   - Magnet text NEVER persisted (security model).
// ===========================================================================

fn _err_code(resp: &Value) -> String {
    resp.get("error")
        .and_then(|e| e.get("code"))
        .and_then(|c| c.as_str())
        .unwrap_or("unknown")
        .to_string()
}

/// Guard for the standard `{"ok": bool, ...}` sidecar response shape.
/// Returns `Ok(())` when `ok == true`, otherwise propagates the sidecar's
/// error code via [`_err_code`]. Error string is byte-identical to the
/// inlined `return Err(_err_code(&resp))` it replaces.
fn ensure_ok(resp: &Value) -> Result<(), String> {
    if resp.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        Ok(())
    } else {
        Err(_err_code(resp))
    }
}

/// Read a string field off a sidecar response with the codebase's standard
/// fallback (`""` when missing or not a string). Mirrors the inlined
/// `resp.get(key).and_then(|s| s.as_str()).unwrap_or("").to_string()` chain.
fn str_field(resp: &Value, key: &str) -> String {
    resp.get(key).and_then(|v| v.as_str()).unwrap_or("").to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RdUserInfo {
    #[serde(default)]
    pub username: String,
    #[serde(default, rename = "type")]
    pub r#type: String,
    #[serde(default)]
    pub expiration: String,
    #[serde(default)]
    pub points: i64,
}

#[derive(Serialize)]
pub struct RdHasTokenResult {
    pub present: bool,
}

#[tauri::command]
pub async fn rd_has_token() -> Result<RdHasTokenResult, String> {
    let present = secret_store::get_rd_token()?.is_some();
    Ok(RdHasTokenResult { present })
}

/// Gate a "test connection" candidate before it reaches the sidecar. Same
/// format rule as every credential-store write path (F-04): a value that
/// cannot be a token would otherwise go into an HTTP header and come back
/// as an opaque internal error instead of a format message.
fn check_candidate_token(token: &str) -> Result<(), String> {
    if token.is_empty() {
        return Err("rd_no_token".to_string());
    }
    if !secret_store::is_valid_rd_token(token) {
        return Err(secret_store::RD_TOKEN_FORMAT_ERR.to_string());
    }
    Ok(())
}

/// Validate a candidate token without persisting it. Used by the settings
/// dialog's "test connection" affordance.
#[tauri::command]
pub async fn rd_test_token(
    sidecar: State<'_, SidecarManager>,
    token: String,
) -> Result<RdUserInfo, String> {
    rd_test_token_with(&sidecar, token).await
}

fn parse_rd_user(mut resp: Value) -> Result<RdUserInfo, String> {
    ensure_ok(&resp)?;
    let user = resp.get_mut("user").map(Value::take).unwrap_or(Value::Null);
    serde_json::from_value(user).map_err(|e| e.to_string())
}

/// Body of [`rd_test_token`], taking the manager directly so tests can drive
/// it with `SidecarManager::dead_for_tests`.
async fn rd_test_token_with(sidecar: &SidecarManager, token: String) -> Result<RdUserInfo, String> {
    check_candidate_token(&token)?;
    let resp = sidecar
        .request("rd_user", json!({ "token": token }))
        .await?;
    parse_rd_user(resp)
}

/// Persist a token to the credential store + push to the running sidecar.
///
/// Format validation lives in [`secret_store::is_valid_rd_token`] so every
/// path that writes the credential store applies the same rule (F-04).
/// We pre-check here for an immediate user-facing error code; `set_rd_token`
/// itself also revalidates as a belt-and-suspenders guard.
#[tauri::command]
pub async fn rd_save_token(
    sidecar: State<'_, SidecarManager>,
    token: String,
) -> Result<(), String> {
    if !token.is_empty() && !secret_store::is_valid_rd_token(&token) {
        return Err(secret_store::RD_TOKEN_FORMAT_ERR.to_string());
    }
    secret_store::set_rd_token(&token)?;
    let payload: Value = if token.is_empty() {
        json!({ "token": Value::Null })
    } else {
        json!({ "token": token })
    };
    let resp = sidecar.request("rd_set_token", payload).await?;
    ensure_ok(&resp)?;
    // The local `token` String drops here; the only persisted copy is in
    // the credential store and the sidecar's in-memory state.
    Ok(())
}

#[tauri::command]
pub async fn rd_clear_token(sidecar: State<'_, SidecarManager>) -> Result<(), String> {
    secret_store::delete_rd_token()?;
    let resp = sidecar
        .request("rd_set_token", json!({ "token": Value::Null }))
        .await?;
    ensure_ok(&resp)?;
    Ok(())
}

/// Account snapshot for a token already saved in the credential store.
/// Returns the same shape as rd_test_token; separate command so the UI
/// can avoid sending the secret across IPC just to refresh the display.
#[tauri::command]
pub async fn rd_check_user(sidecar: State<'_, SidecarManager>) -> Result<RdUserInfo, String> {
    let resp = sidecar.request("rd_user", Value::Null).await?;
    parse_rd_user(resp)
}

#[derive(Default, Deserialize)]
pub struct RdSendOptions {
    pub strategy: Option<String>,
    pub min_size_mb: Option<u32>,
    pub cache_wait: Option<u32>,
    /// Display-only metadata so a "pending" outcome can be persisted with
    /// the JavDB code/size label (sidecar doesn't know these).
    pub code: Option<String>,
    pub size_label: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RdLink {
    pub original: String,
    pub download: String,
    pub filename: String,
    #[serde(default)]
    pub filesize: i64,
    #[serde(default)]
    pub streamable: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum RdSendOutcome {
    Completed {
        torrent_id: String,
        name: String,
        links: Vec<RdLink>,
    },
    Pending {
        torrent_id: String,
        name: String,
        rd_status: String,
        progress: f64,
    },
}

fn take_rd_links(resp: &mut Value) -> Result<Vec<RdLink>, String> {
    match resp.get_mut("links").map(Value::take) {
        Some(v) => serde_json::from_value(v).map_err(|e| e.to_string()),
        None => Ok(Vec::new()),
    }
}

enum ParsedRdSend {
    Completed(RdSendOutcome),
    Pending {
        outcome: RdSendOutcome,
        entry: PendingEntry,
    },
}

fn build_rd_send_payload(handle_id: &str, opts: &RdSendOptions) -> Value {
    let mut payload = json!({ "handle_id": handle_id });
    if let Some(s) = &opts.strategy {
        payload["strategy"] = json!(s);
    }
    if let Some(n) = opts.min_size_mb {
        payload["min_size_mb"] = json!(n);
    }
    if let Some(n) = opts.cache_wait {
        payload["cache_wait"] = json!(n);
    }
    payload
}

fn parse_rd_send_response(mut resp: Value, opts: RdSendOptions) -> Result<ParsedRdSend, String> {
    ensure_ok(&resp)?;

    let status = resp
        .get("status")
        .and_then(|s| s.as_str())
        .unwrap_or("");
    let torrent_id = str_field(&resp, "torrent_id");
    let name = str_field(&resp, "name");

    if status == "completed" {
        let links = take_rd_links(&mut resp)?;
        return Ok(ParsedRdSend::Completed(RdSendOutcome::Completed {
            torrent_id,
            name,
            links,
        }));
    }

    let rd_status = str_field(&resp, "rd_status");
    let progress = resp
        .get("progress")
        .and_then(|n| n.as_f64())
        .unwrap_or(0.0);
    let strategy_used = resp
        .get("strategy")
        .and_then(|s| s.as_str())
        .unwrap_or("smart")
        .to_string();

    let mut entry = PendingEntry::new(
        torrent_id.clone(),
        opts.code.unwrap_or_default(),
        name.clone(),
        opts.size_label.unwrap_or_default(),
        strategy_used,
    );
    entry.last_rd_status = rd_status.clone();
    entry.last_progress = progress;

    Ok(ParsedRdSend::Pending {
        outcome: RdSendOutcome::Pending {
            torrent_id,
            name,
            rd_status,
            progress,
        },
        entry,
    })
}

fn redact_log_urls(raw: &str) -> String {
    raw.split_whitespace()
        .map(|tok| {
            let lower = tok.to_ascii_lowercase();
            if lower.starts_with("http://") || lower.starts_with("https://") {
                crate::download_guard::redact_download_url(tok)
            } else {
                tok.to_string()
            }
        })
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
async fn apply_rd_send_side_effects<F, Fut>(
    parsed: ParsedRdSend,
    data_dir: &Path,
    code: &str,
    ingest_fn: F,
) -> Result<RdSendOutcome, String>
where
    F: FnOnce(String, String, Vec<RdLink>) -> Fut,
    Fut: std::future::Future<Output = Result<Vec<DownloadItem>, String>>,
{
    match parsed {
        ParsedRdSend::Completed(outcome) => {
            if let RdSendOutcome::Completed {
                ref torrent_id,
                ref links,
                ..
            } = outcome
            {
                if let Err(e) = ingest_fn(torrent_id.clone(), code.to_string(), links.clone()).await
                {
                    eprintln!(
                        "[rd_send_magnet] best-effort download ingest failed for torrent {}: {}",
                        torrent_id,
                        redact_log_urls(&e)
                    );
                }
            }
            Ok(outcome)
        }
        ParsedRdSend::Pending { outcome, entry } => {
            pending::add(data_dir, entry)?;
            Ok(outcome)
        }
    }
}

/// Send one magnet (by handle_id) to RD. Returns either the unrestricted
/// links (cache hit / quick cache) or a Pending outcome. In the pending
/// case the entry is also persisted to pending_torrents.json so the
/// frontend's "retry" loop can find it on next launch.
/// In the completed case, unrestricted links are best-effort ingested into
/// the Rust-side DownloadManager queue.
#[tauri::command]
pub async fn rd_send_magnet(
    sidecar: State<'_, SidecarManager>,
    pending_store: State<'_, PendingStore>,
    download_manager: State<'_, Arc<DownloadManager>>,
    handle_id: String,
    options: Option<RdSendOptions>,
) -> Result<RdSendOutcome, String> {
    let opts = options.unwrap_or_default();
    let code = opts.code.clone().unwrap_or_default();
    let payload = build_rd_send_payload(&handle_id, &opts);
    let resp = sidecar.request("rd_send_magnet", payload).await?;
    match parse_rd_send_response(resp, opts)? {
        ParsedRdSend::Completed(outcome) => {
            if let RdSendOutcome::Completed {
                ref torrent_id,
                ref links,
                ..
            } = outcome
            {
                if let Err(e) = download_manager
                    .ingest_rd_links(torrent_id, &code, links)
                    .await
                {
                    eprintln!(
                        "[rd_send_magnet] best-effort download ingest failed for torrent {}: {}",
                        torrent_id,
                        redact_log_urls(&e)
                    );
                }
            }
            Ok(outcome)
        }
        ParsedRdSend::Pending { outcome, entry } => {
            let store = pending_store.inner().clone();
            tauri::async_runtime::spawn_blocking(move || store.add(entry))
                .await
                .map_err(|e| format!("pending add task failed: {e}"))??;
            Ok(outcome)
        }
    }
}

#[derive(Debug, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum RdCheckOutcome {
    Completed {
        torrent_id: String,
        name: String,
        links: Vec<RdLink>,
    },
    Pending {
        torrent_id: String,
        name: String,
        rd_status: String,
        progress: f64,
    },
    Missing {
        torrent_id: String,
    },
}

fn parse_rd_check_response(mut resp: Value, torrent_id: String) -> Result<RdCheckOutcome, String> {
    ensure_ok(&resp)?;

    let status = resp.get("status").and_then(|s| s.as_str()).unwrap_or("");
    if status == "completed" {
        let name = str_field(&resp, "name");
        let links = take_rd_links(&mut resp)?;
        return Ok(RdCheckOutcome::Completed {
            torrent_id,
            name,
            links,
        });
    }
    if status == "missing" {
        return Ok(RdCheckOutcome::Missing { torrent_id });
    }

    let name = str_field(&resp, "name");
    let rd_status = str_field(&resp, "rd_status");
    let progress = resp
        .get("progress")
        .and_then(|n| n.as_f64())
        .unwrap_or(0.0);
    Ok(RdCheckOutcome::Pending {
        torrent_id,
        name,
        rd_status,
        progress,
    })
}

#[cfg(test)]
async fn apply_rd_check_side_effects<F, Fut>(
    outcome: &RdCheckOutcome,
    data_dir: &Path,
    ingest_fn: F,
) -> Result<(), String>
where
    F: FnOnce(String, String, Vec<RdLink>) -> Fut,
    Fut: std::future::Future<Output = Result<Vec<DownloadItem>, String>>,
{
    match outcome {
        RdCheckOutcome::Completed {
            torrent_id, links, ..
        } => {
            let code = pending::get_code(data_dir, torrent_id)
                .unwrap_or_else(|e| {
                    eprintln!(
                        "[rd_check_pending] failed to read pending code for torrent {torrent_id}: {}",
                        redact_log_urls(&e)
                    );
                    None
                })
                .unwrap_or_default();
            if let Err(e) = ingest_fn(torrent_id.clone(), code, links.clone()).await {
                eprintln!(
                    "[rd_check_pending] best-effort download ingest failed for torrent {torrent_id}: {}",
                    redact_log_urls(&e)
                );
            }
            pending::remove(data_dir, torrent_id)?;
        }
        RdCheckOutcome::Missing { torrent_id } => {
            pending::remove(data_dir, torrent_id)?;
        }
        RdCheckOutcome::Pending {
            torrent_id,
            rd_status,
            progress,
            ..
        } => {
            pending::update_status(data_dir, torrent_id, rd_status, *progress)?;
        }
    }
    Ok(())
}

/// Re-poll a previously-pending torrent. Always updates pending_torrents.json:
///   - on `completed` → reads `code` via `pending::get_code`, best-effort ingests
///     links into `DownloadManager`, then removes the pending entry.
///   - on `missing` → entry removed.
///   - on `pending` → entry's last_progress / last_rd_status / last_checked_at refreshed.
#[tauri::command]
pub async fn rd_check_pending(
    sidecar: State<'_, SidecarManager>,
    pending_store: State<'_, PendingStore>,
    download_manager: State<'_, Arc<DownloadManager>>,
    torrent_id: String,
    strategy: Option<String>,
) -> Result<RdCheckOutcome, String> {
    let mut payload = json!({ "torrent_id": torrent_id });
    if let Some(s) = strategy {
        payload["strategy"] = json!(s);
    }
    let resp = sidecar.request("rd_check_pending", payload).await?;
    let outcome = parse_rd_check_response(resp, torrent_id)?;
    let store = pending_store.inner().clone();
    match &outcome {
        RdCheckOutcome::Completed {
            torrent_id, links, ..
        } => {
            let id_for_code = torrent_id.clone();
            let store_for_code = store.clone();
            let code = tauri::async_runtime::spawn_blocking(move || {
                store_for_code.get_code(&id_for_code)
            })
            .await
            .map_err(|e| format!("pending get_code task failed: {e}"))?
            .unwrap_or_else(|e| {
                eprintln!(
                    "[rd_check_pending] failed to read pending code for torrent {torrent_id}: {}",
                    redact_log_urls(&e)
                );
                None
            })
            .unwrap_or_default();
            if let Err(e) = download_manager
                .ingest_rd_links(torrent_id, &code, links)
                .await
            {
                eprintln!(
                    "[rd_check_pending] best-effort download ingest failed for torrent {torrent_id}: {}",
                    redact_log_urls(&e)
                );
            }
            let id = torrent_id.clone();
            tauri::async_runtime::spawn_blocking(move || store.remove(&id))
                .await
                .map_err(|e| format!("pending remove task failed: {e}"))??;
        }
        RdCheckOutcome::Missing { torrent_id } => {
            let id = torrent_id.clone();
            tauri::async_runtime::spawn_blocking(move || store.remove(&id))
                .await
                .map_err(|e| format!("pending remove task failed: {e}"))??;
        }
        RdCheckOutcome::Pending {
            torrent_id,
            rd_status,
            progress,
            ..
        } => {
            let id = torrent_id.clone();
            let status = rd_status.clone();
            let prog = *progress;
            tauri::async_runtime::spawn_blocking(move || store.update_status(&id, &status, prog))
                .await
                .map_err(|e| format!("pending update task failed: {e}"))??;
        }
    }
    Ok(outcome)
}

/// Blocking body of `pending_list`: always re-read `pending_torrents.json` through
/// the store (under its Mutex, 4 MiB cap enforced by `pending::load`) so the UI's
/// 「重讀本機紀錄」 sees external edits. On a read/parse/size error the cached list is
/// left untouched and the error is returned.
pub(crate) fn pending_list_blocking(store: &PendingStore) -> Result<Vec<PendingEntry>, String> {
    store.reload()
}

#[tauri::command]
pub async fn pending_list(
    pending_store: State<'_, PendingStore>,
) -> Result<Vec<PendingEntry>, String> {
    let store = pending_store.inner().clone();
    tauri::async_runtime::spawn_blocking(move || pending_list_blocking(&store))
        .await
        .map_err(|e| format!("pending list task failed: {e}"))?
}

#[tauri::command]
pub async fn pending_remove(
    pending_store: State<'_, PendingStore>,
    torrent_id: String,
) -> Result<Vec<PendingEntry>, String> {
    let store = pending_store.inner().clone();
    tauri::async_runtime::spawn_blocking(move || store.remove(&torrent_id))
        .await
        .map_err(|e| format!("pending remove task failed: {e}"))?
}

#[tauri::command]
pub async fn pending_clear(pending_store: State<'_, PendingStore>) -> Result<(), String> {
    let store = pending_store.inner().clone();
    tauri::async_runtime::spawn_blocking(move || store.clear())
        .await
        .map_err(|e| format!("pending clear task failed: {e}"))?
}

// ===========================================================================
// Local Real-Debrid Download Manager commands
// ===========================================================================

pub(crate) fn resolve_existing_download_dir(
    path: Option<String>,
    configured_dir: &str,
) -> Result<PathBuf, String> {
    let raw = match path {
        Some(p) if !p.trim().is_empty() => p.trim().to_string(),
        _ => configured_dir.trim().to_string(),
    };
    if raw.is_empty() {
        return Err("no_download_dir: 尚未設定下載資料夾".to_string());
    }
    let dir = PathBuf::from(&raw);
    if !dir.is_dir() {
        return Err(format!(
            "dir_not_writable: 下載資料夾不存在 ({})",
            dir.display()
        ));
    }
    Ok(dir)
}

#[tauri::command]
pub async fn download_list(
    download_manager: State<'_, Arc<DownloadManager>>,
) -> Result<Vec<DownloadItem>, String> {
    Ok(download_manager.list())
}

#[tauri::command]
pub async fn download_enqueue(
    download_manager: State<'_, Arc<DownloadManager>>,
    items: Vec<DownloadEnqueueInput>,
) -> Result<Vec<DownloadItem>, String> {
    download_manager.enqueue(items).await
}

#[tauri::command]
pub async fn download_start(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    download_manager: State<'_, Arc<DownloadManager>>,
    task_id: String,
) -> Result<DownloadItem, String> {
    let s = crate::settings::read_settings(app, path_manager)?;
    download_manager
        .start(&task_id, &s.download.download_dir)
        .await
}

#[tauri::command]
pub async fn download_start_all(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    download_manager: State<'_, Arc<DownloadManager>>,
) -> Result<Vec<DownloadItem>, String> {
    let s = crate::settings::read_settings(app, path_manager)?;
    download_manager.start_all(&s.download.download_dir).await
}

#[tauri::command]
pub async fn download_pause(
    download_manager: State<'_, Arc<DownloadManager>>,
    task_id: String,
) -> Result<DownloadItem, String> {
    download_manager.pause(&task_id).await
}

#[tauri::command]
pub async fn download_pause_all(
    download_manager: State<'_, Arc<DownloadManager>>,
) -> Result<Vec<DownloadItem>, String> {
    download_manager.pause_all().await
}

#[tauri::command]
pub async fn download_cancel(
    download_manager: State<'_, Arc<DownloadManager>>,
    task_id: String,
    delete_part: Option<bool>,
) -> Result<DownloadItem, String> {
    download_manager.cancel(&task_id, delete_part).await
}

#[tauri::command]
pub async fn download_retry(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    download_manager: State<'_, Arc<DownloadManager>>,
    task_id: String,
) -> Result<DownloadItem, String> {
    let s = crate::settings::read_settings(app, path_manager)?;
    download_manager
        .retry(&task_id, &s.download.download_dir)
        .await
}

#[tauri::command]
pub async fn download_retry_failed(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    download_manager: State<'_, Arc<DownloadManager>>,
) -> Result<Vec<DownloadItem>, String> {
    let s = crate::settings::read_settings(app, path_manager)?;
    download_manager
        .retry_failed(&s.download.download_dir)
        .await
}

#[tauri::command]
pub async fn download_remove(
    download_manager: State<'_, Arc<DownloadManager>>,
    task_id: String,
    delete_part: Option<bool>,
) -> Result<Vec<DownloadItem>, String> {
    download_manager.remove(&task_id, delete_part).await
}

#[tauri::command]
pub async fn download_clear_completed(
    download_manager: State<'_, Arc<DownloadManager>>,
) -> Result<Vec<DownloadItem>, String> {
    download_manager.clear_completed().await
}

#[tauri::command]
pub async fn download_pick_dir(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
) -> Result<Option<String>, String> {
    let dialog_app = app.clone();
    let picked = tauri::async_runtime::spawn_blocking(move || {
        dialog_app.dialog().file().blocking_pick_folder()
    })
    .await
    .map_err(|e| format!("folder dialog join failed: {e}"))?;

    let Some(file_path) = picked else {
        return Ok(None);
    };
    let path_buf = file_path
        .into_path()
        .map_err(|e| format!("invalid folder path: {e}"))?;
    let dir_str = path_buf.to_string_lossy().trim().to_string();
    if dir_str.is_empty() {
        return Ok(None);
    }

    let mut s = crate::settings::read_settings(app.clone(), app.state::<PathManager>())?;
    s.download.download_dir = dir_str.clone();
    crate::settings::write_settings(app, path_manager, s)?;
    Ok(Some(dir_str))
}

#[tauri::command]
pub async fn download_open_dir(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    path: Option<String>,
) -> Result<(), String> {
    let configured = if path.as_deref().map(str::trim).unwrap_or("").is_empty() {
        crate::settings::read_settings(app, path_manager)?
            .download
            .download_dir
    } else {
        String::new()
    };
    let dir = resolve_existing_download_dir(path, &configured)?;
    open_in_explorer(&dir)
}

#[tauri::command]
pub async fn download_set_concurrency(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    download_manager: State<'_, Arc<DownloadManager>>,
    max_concurrency: u32,
) -> Result<u32, String> {
    let clamped = download_manager.set_concurrency(max_concurrency);
    let mut s = crate::settings::read_settings(app.clone(), app.state::<PathManager>())?;
    s.download.max_concurrency = clamped;
    crate::settings::write_settings(app, path_manager, s)?;
    Ok(clamped)
}

// ===========================================================================
// M7a-lite: Manual legacy data import
//
// Both commands require an explicit `source_dir` from the user. There is
// NO auto-discovery on app launch. The `get_legacy_default_dir` command
// exists purely so dev/test runs can pre-fill the input via the
// JAVDB_LEGACY_IMPORT_DIR environment variable; the value is never read
// without an explicit user action ("preview" / "apply" button).
// ===========================================================================

/// Returns the value of `JAVDB_LEGACY_IMPORT_DIR` if set, else empty
/// string. Used by the frontend to pre-fill the legacy-import path
/// input during dev/test. No file I/O.
#[tauri::command]
pub fn get_legacy_default_dir() -> String {
    std::env::var("JAVDB_LEGACY_IMPORT_DIR").unwrap_or_default()
}

#[tauri::command]
pub fn preview_legacy_import(source_dir: String) -> Result<LegacyImportPreview, String> {
    let trimmed = source_dir.trim();
    if trimmed.is_empty() {
        return Err("source_dir is empty".to_string());
    }
    Ok(legacy_import::preview(std::path::Path::new(trimmed)))
}

#[tauri::command]
pub async fn apply_legacy_import(
    app: AppHandle,
    path_manager: State<'_, PathManager>,
    pending_store: State<'_, PendingStore>,
    sidecar: State<'_, SidecarManager>,
    source_dir: String,
) -> Result<LegacyImportReport, String> {
    let src = validate_legacy_source(&source_dir, &path_manager.data_dir)?;

    let mut report = LegacyImportReport::default();
    let preview = legacy_import::preview(&src);
    report.warnings.extend(preview.warnings);

    if preview.env_present {
        import_env_block(&app, &path_manager.data_dir, &sidecar, &src, &mut report).await;
    }
    if preview.cookies_present {
        import_cookies_block(&path_manager.data_dir, &src, &mut report);
    }
    if preview.pending_present {
        let store = pending_store.inner().clone();
        let src_clone = src.clone();
        let mut pending_report = tauri::async_runtime::spawn_blocking(move || {
            let mut r = LegacyImportReport::default();
            import_pending_block_with_store(&store, &src_clone, &mut r);
            r
        })
        .await
        .map_err(|e| format!("legacy pending import task failed: {e}"))?;
        report.pending_imported = pending_report.pending_imported;
        report.pending_skipped = pending_report.pending_skipped;
        report.sources.append(&mut pending_report.sources);
        report.warnings.append(&mut pending_report.warnings);
    }

    Ok(report)
}

/// Validate `source_dir` for `apply_legacy_import`: non-empty, a real
/// directory, and not the app data dir (which would degenerate into a
/// self-copy).
fn validate_legacy_source(source_dir: &str, data_dir: &Path) -> Result<PathBuf, String> {
    let trimmed = source_dir.trim();
    if trimmed.is_empty() {
        return Err("source_dir is empty".to_string());
    }
    let src = Path::new(trimmed);
    if !src.is_dir() {
        return Err(format!("source_dir is not a directory: {}", src.display()));
    }
    let same_as_data = src
        .canonicalize()
        .ok()
        .and_then(|s| data_dir.canonicalize().ok().map(|d| s == d))
        .unwrap_or(false);
    if same_as_data {
        return Err("source_dir must not be the app data directory".to_string());
    }
    Ok(src.to_path_buf())
}

/// Read `.env` from `src`, parse it, then route the optional RD token to
/// the credential store / sidecar and the non-secret settings patch to
/// the tauri-plugin-store. All failures are appended to `report.warnings`.
///
/// `deny(unused_variables)`: this body needs an `AppHandle`, so no unit test
/// reaches it. Dropping the `push_imported_settings` call leaves
/// `saved_settings` unused, which this turns into a build error instead of a
/// silently stale sidecar.
#[deny(unused_variables)]
async fn import_env_block(
    app: &AppHandle,
    data_dir: &Path,
    sidecar: &SidecarManager,
    src: &Path,
    report: &mut LegacyImportReport,
) {
    let raw = match read_legacy_env(src).await {
        Ok(s) => s,
        Err(e) => {
            report.warnings.push(format!("read .env failed: {e}"));
            return;
        }
    };
    let parsed = legacy_import::parse_env(&raw);
    report
        .warnings
        .extend(parsed.warnings.iter().map(|w| format!(".env: {w}")));

    if let Some(token) = parsed.token.as_deref() {
        import_rd_token(sidecar, src, token, report).await;
    }
    if !parsed.settings_patch.is_empty() {
        // Push what was saved to the running sidecar too; otherwise its
        // in-memory settings stay stale until the next restart.
        if let Some(saved_settings) =
            import_env_settings_patch(app, data_dir, src, &parsed.settings_patch, report)
        {
            push_imported_settings(sidecar, saved_settings, report).await;
        }
    }
}

/// Read `<src>/.env` off the async runtime: a blocking read inside an async
/// command would stall a worker thread for as long as the (user-chosen,
/// possibly network) path takes.
async fn read_legacy_env(src: &Path) -> Result<String, String> {
    let env_path = src.join(legacy_import::LEGACY_ENV_FILE);
    tauri::async_runtime::spawn_blocking(move || std::fs::read_to_string(env_path))
        .await
        .map_err(|e| e.to_string())?
        .map_err(|e| e.to_string())
}

/// Send imported settings to the running sidecar; a failed push becomes an
/// import warning rather than aborting the rest of the import.
async fn push_imported_settings(
    sidecar: &SidecarManager,
    saved_settings: Value,
    report: &mut LegacyImportReport,
) {
    let result = sidecar
        .request("update_settings", settings_push_body(saved_settings))
        .await;
    if let Some(w) = settings_push_warning(result) {
        report.warnings.push(w);
    }
}

/// Body for pushing imported settings to the running sidecar. Blanks
/// `rd.api_token` again, as `update_sidecar_settings` does, so this path
/// cannot ship the token even if the importer's own sweep goes away.
fn settings_push_body(mut settings: Value) -> Value {
    blank_rd_api_token(&mut settings);
    json!({ "settings": settings })
}

/// Map the sidecar's `update_settings` reply to an import warning, if any.
fn settings_push_warning(result: Result<Value, String>) -> Option<String> {
    match result {
        Ok(resp) if resp.get("ok").and_then(Value::as_bool).unwrap_or(false) => None,
        Ok(resp) => Some(format!("sidecar update_settings: {}", _err_code(&resp))),
        Err(e) => Some(format!("sidecar update_settings: {e}")),
    }
}

/// Pre-validation for a legacy RD token before any side effect. Returns
/// `Ok(())` if the value matches the Real-Debrid token format, otherwise
/// the warning string that should land in [`LegacyImportReport::warnings`].
/// Pure function — testable without touching the credential store or
/// sidecar.
pub(crate) fn validate_legacy_rd_token(token: &str) -> Result<(), String> {
    if secret_store::is_valid_rd_token(token) {
        Ok(())
    } else {
        Err(
            "ignored legacy RD_API_TOKEN: value does not match the Real-Debrid \
             API token format (expected ≤255 ASCII alphanumeric chars); \
             credential store and sidecar left untouched"
                .to_string(),
        )
    }
}

/// Hand a recovered `RD_API_TOKEN` to the credential store and ask the
/// running sidecar to use it. Never written into settings.json.
///
/// A malformed value short-circuits BEFORE the credential store or
/// sidecar see it: otherwise we'd end up in a half-success state where
/// the keyring held a dirty token but `rd_token_imported` stayed
/// `false`, and the next sidecar restart would pick up the dirty value
/// from the keyring at handshake time (F-04 cross-path leak).
async fn import_rd_token(
    sidecar: &SidecarManager,
    src: &Path,
    token: &str,
    report: &mut LegacyImportReport,
) {
    if let Err(msg) = validate_legacy_rd_token(token) {
        report.warnings.push(msg);
        // rd_token_imported stays at its default `false`; do not append
        // to `sources` since nothing was imported.
        return;
    }
    if let Err(e) = secret_store::set_rd_token(token) {
        report.warnings.push(format!("credential store: {e}"));
        return;
    }
    let resp = match sidecar.request("rd_set_token", json!({ "token": token })).await {
        Ok(r) => r,
        Err(e) => {
            report.warnings.push(format!("sidecar: {e}"));
            return;
        }
    };
    if resp.get("ok").and_then(Value::as_bool).unwrap_or(false) {
        report.rd_token_imported = true;
        report
            .sources
            .push(format!("{}/.env (RD_API_TOKEN)", src.display()));
    } else {
        report
            .warnings
            .push(format!("sidecar rd_set_token: {}", _err_code(&resp)));
    }
}

fn merge_and_clamp_settings_value(
    existing: Option<Value>,
    patch: &Map<String, Value>,
) -> Value {
    let mut base = existing.unwrap_or_else(|| {
        serde_json::to_value(crate::settings::Settings::default()).unwrap_or(Value::Null)
    });
    legacy_import::apply_settings_patch(&mut base, patch);
    blank_rd_api_token(&mut base);
    // Round-trip through the typed shape so the imported values land on disk
    // already clamped. A legacy `.env` can carry RD_CACHE_WAIT=1, and
    // assign_u32_setting only checks that it parses as u32 — writing that
    // through untouched leaves a settings.json that makes every later RD send
    // fail inside sidecar_manager's timeout gate. Non-deserializable payloads
    // keep the raw value: the importer's job is best-effort migration, not
    // validation, and read_settings clamps on the way out regardless.
    if let Ok(typed) = crate::settings::Settings::deserialize(&base) {
        if let Ok(v) = serde_json::to_value(crate::settings::clamp_rd_settings(typed)) {
            base = v;
        }
    }
    base
}

/// Merge a non-secret `.env` settings patch into the tauri-plugin-store
/// settings.json. Always blanks `rd.api_token` belt-and-suspenders.
fn import_env_settings_patch(
    app: &AppHandle,
    data_dir: &Path,
    src: &Path,
    patch: &Map<String, Value>,
    report: &mut LegacyImportReport,
) -> Option<Value> {
    let store_path = data_dir.join(crate::STORE_FILE);
    let store = match app.store(&store_path) {
        Ok(s) => s,
        Err(e) => {
            report.warnings.push(format!("settings store: {e}"));
            return None;
        }
    };
    let base = merge_and_clamp_settings_value(store.get("settings"), patch);
    store.set("settings", base.clone());
    if let Err(e) = store.save() {
        report.warnings.push(format!("settings save: {e}"));
        return None;
    }
    report.env_imported = true;
    report
        .sources
        .push(format!("{}/.env (settings)", src.display()));
    Some(base)
}

/// Force `settings.rd.api_token` to an empty string in-place, regardless
/// of whether the field was present before. Used as a defensive sweep
/// before we save settings.json so a future patch can never reintroduce
/// the token into the on-disk settings.
pub(crate) fn blank_rd_api_token(settings: &mut Value) {
    if let Some(rd) = settings.get_mut("rd").and_then(Value::as_object_mut) {
        if let Some(t) = rd.get_mut("api_token") {
            *t = Value::String(String::new());
        }
    }
}

/// Copy `cookies.txt` from `src` into the data dir, refusing to copy a
/// file onto itself when the user pointed at data_dir.
fn import_cookies_block(data_dir: &Path, src: &Path, report: &mut LegacyImportReport) {
    let src_cookies = src.join(legacy_import::LEGACY_COOKIES_FILE);
    let dst_cookies = data_dir.join(legacy_import::LEGACY_COOKIES_FILE);
    if let Err(e) = std::fs::create_dir_all(data_dir) {
        report.warnings.push(format!("mkdir data_dir: {e}"));
    }
    let same = src_cookies
        .canonicalize()
        .ok()
        .and_then(|s| dst_cookies.canonicalize().ok().map(|d| s == d))
        .unwrap_or(false);
    if same {
        report
            .warnings
            .push("cookies.txt: source and destination are the same path".into());
        return;
    }
    match std::fs::copy(&src_cookies, &dst_cookies) {
        Ok(_) => {
            report.cookies_imported = true;
            // The running sidecar received its cookies during the
            // startup handshake and does not re-read cookies.txt.
            // Keep this as an explicit report warning instead of
            // silently implying the new JavDB session is live now.
            report.warnings.push(
                "cookies.txt imported; restart the app before JavDB fetch uses the new cookies"
                    .into(),
            );
            report
                .sources
                .push(format!("{}/cookies.txt", src.display()));
        }
        Err(e) => report.warnings.push(format!("cookies copy: {e}")),
    }
}

/// Read the legacy `pending_torrents.json`, merge it against the current
/// pending store under `PendingStore`'s lock, and persist + update the
/// in-memory cache atomically.
fn import_pending_block_with_store(
    store: &PendingStore,
    src: &Path,
    report: &mut LegacyImportReport,
) {
    let src_pending = src.join(legacy_import::LEGACY_PENDING_FILE);
    let raw = match std::fs::read_to_string(&src_pending) {
        Ok(r) => r,
        Err(e) => {
            report.warnings.push(format!("read pending JSON failed: {e}"));
            return;
        }
    };
    let result = store.modify_and_save(|existing| {
        let (merged, imported, skipped) = legacy_import::merge_legacy_pending(&raw, existing)
            .map_err(|e| format!("pending merge: {e}"))?;
        Ok((Some(merged), (imported, skipped)))
    });
    match result {
        Ok((imported, skipped)) => {
            report.pending_imported = imported;
            report.pending_skipped = skipped;
            report
                .sources
                .push(format!("{}/pending_torrents.json", src.display()));
        }
        Err(e) => report.warnings.push(e),
    }
}

#[cfg(test)]
fn import_pending_block(data_dir: &Path, src: &Path, report: &mut LegacyImportReport) {
    let store = PendingStore::new(data_dir.to_path_buf());
    import_pending_block_with_store(&store, src, report);
}

// ===========================================================================
// M7b: Cookies status + data/logs dir helpers
//
// Cookies live in the credential store (cookie_store.rs). The UI must be
// able to surface presence / size / mtime so the user knows whether the
// app has any session at all — but the cookie BODY must never leave Rust
// (don't read the file contents, don't echo to logs).
// ===========================================================================

const COOKIES_FILE_NAME: &str = "cookies.txt";

#[derive(Debug, Clone, Serialize)]
pub struct CookiesStatus {
    pub present: bool,
    pub path: String,
    /// ISO-8601 UTC string. `None` if the cookies live in the credential
    /// store, the file is missing, or the OS doesn't give us mtime (e.g.
    /// exotic filesystem).
    pub modified_iso: Option<String>,
    pub size_bytes: u64,
    /// Where the cookies actually live.
    ///
    /// - `"none"` — nothing configured; UI shows "create template".
    /// - `"file"` — plaintext `cookies.txt` present (legacy; will be
    ///   migrated to the credential store on next handshake).
    /// - `"keyring"` — OS credential store (post-migration steady state).
    pub storage: String,
}

/// Pure helper — reports cookies.txt status WITHOUT reading the file
/// contents (only `metadata`). Used by both the Tauri command and the
/// unit tests. The cookie BODY never crosses this boundary.
///
/// Reporting precedence:
///   1. File exists → `storage: "file"` with size + mtime. This is the
///      transient state after a user just pasted cookies; the next
///      handshake migrates it to the credential store.
///   2. `in_keyring == true` → `storage: "keyring"`, `present: true`,
///      no mtime/size (the OS keyring doesn't expose them).
///   3. Neither → `storage: "none"`, `present: false`.
///
/// `in_keyring` is passed in as a bool so unit tests don't have to touch
/// the real OS credential store (which would otherwise see real cookies
/// from a developer machine and break test determinism). The public
/// [`cookies_status_for`] wrapper queries the keyring for production
/// callers.
pub(crate) fn cookies_status_with_keyring(
    data_dir: &std::path::Path,
    in_keyring: bool,
) -> CookiesStatus {
    let path = data_dir.join(COOKIES_FILE_NAME);
    let path_display = path.display().to_string();

    if let Ok(meta) = std::fs::metadata(&path) {
        let modified_iso = meta
            .modified()
            .ok()
            .map(|st| chrono::DateTime::<chrono::Utc>::from(st).to_rfc3339());
        return CookiesStatus {
            present: true,
            path: path_display,
            modified_iso,
            size_bytes: meta.len(),
            storage: "file".to_string(),
        };
    }

    CookiesStatus {
        present: in_keyring,
        path: path_display,
        modified_iso: None,
        size_bytes: 0,
        storage: if in_keyring { "keyring".to_string() } else { "none".to_string() },
    }
}

pub(crate) fn cookies_status_for(data_dir: &std::path::Path) -> CookiesStatus {
    // A keyring backend error is treated the same as "no entry": we never
    // want a transient credential-store failure to hide the fact that the
    // user can still create a fresh template.
    let in_keyring = matches!(
        crate::cookie_store::get_cookies(),
        Ok(Some(ref s)) if !s.is_empty()
    );
    cookies_status_with_keyring(data_dir, in_keyring)
}

#[tauri::command]
pub fn get_cookies_status(path_manager: State<PathManager>) -> CookiesStatus {
    cookies_status_for(&path_manager.data_dir)
}

/// "重新整理 / 套用變更" — run the same file→keyring→delete migration
/// that happens at startup, but on demand and with a live push to the
/// running sidecar (no app restart needed for the new cookies to take
/// effect on the next JavDB fetch).
///
/// Returns the post-migration [`CookiesStatus`] so the UI can re-render
/// directly without a second IPC round-trip.
///
/// Behaviour matrix:
///   - file with real cookie content → keyring write + file delete + sidecar push
///   - file with only the template scaffold → unchanged; status stays `"file"`
///   - file > 64 KiB → rejected (still left on disk for the user to inspect)
///   - no file → falls through to the credential-store snapshot
///
/// Errors from keyring write surface to the caller, but a successful
/// keyring write followed by a failed sidecar push is also reported as
/// an error so the user knows the running session is stale; the file is
/// already deleted by that point so a follow-up "重新整理" will report
/// `storage: "keyring"` and the user can decide whether to restart.
#[tauri::command]
pub async fn migrate_cookies_now(
    sidecar: State<'_, SidecarManager>,
    path_manager: State<'_, PathManager>,
) -> Result<CookiesStatus, String> {
    let cookies_path = path_manager.data_dir.join(COOKIES_FILE_NAME);
    if let Some(migrated) = crate::migrate_cookies_from_file(&cookies_path) {
        push_cookies_to_sidecar(&sidecar, &migrated).await?;
    }
    Ok(cookies_status_for(&path_manager.data_dir))
}

/// Pure validation for [`save_cookies`]. Returns the trimmed value on
/// success or a stable error code:
///   - `"cookies_empty"` — whitespace-only / empty input (the UI's paste
///     box can't infer intent from blank text; refuse here so the caller
///     gets a deterministic error instead of a silent no-op).
///   - [`cookie_store::COOKIES_TOO_LARGE_ERR`] — over the 64 KiB cap.
///
/// Extracted so tests can exercise the rule without touching the OS
/// credential store or the sidecar (which would otherwise need a full
/// Tauri State harness to instantiate).
pub(crate) fn validate_cookies_input(cookies: &str) -> Result<String, String> {
    let trimmed = cookies.trim().to_string();
    if trimmed.is_empty() {
        return Err("cookies_empty".to_string());
    }
    crate::cookie_store::check_cookies_format(&trimmed)?;
    Ok(trimmed)
}

/// Pure helper for [`save_cookies`]: runs validation, persists to the
/// keyring, and removes any stale `cookies.txt` next to the credential
/// store. Returns the trimmed value that was actually stored.
///
/// Extracted so integration tests can verify the keyring + file
/// invariants without standing up a [`SidecarManager`] (which would
/// need a live Tauri app harness). The sidecar push is the caller's
/// responsibility — see [`save_cookies`].
pub(crate) fn save_cookies_local(
    data_dir: &Path,
    cookies: &str,
) -> Result<String, String> {
    let trimmed = validate_cookies_input(cookies)?;
    crate::cookie_store::set_cookies(&trimmed)?;
    // Best-effort: nuke any stale plaintext so the next startup doesn't
    // re-migrate an older file over our fresh keyring value.
    let stale = data_dir.join(COOKIES_FILE_NAME);
    let _ = std::fs::remove_file(&stale);
    Ok(trimmed)
}

/// Direct paste path: take a cookie header string from the UI, validate
/// length, write to the credential store, scrub any stale `cookies.txt`,
/// and push to the running sidecar so the new value is live immediately.
///
/// Empty / whitespace input is rejected — no silent clears via this
/// command; [`clear_cookies`] is the explicit gesture for that.
#[tauri::command]
pub async fn save_cookies(
    sidecar: State<'_, SidecarManager>,
    path_manager: State<'_, PathManager>,
    cookies: String,
) -> Result<CookiesStatus, String> {
    let trimmed = save_cookies_local(&path_manager.data_dir, &cookies)?;
    push_cookies_to_sidecar(&sidecar, &trimmed).await?;
    Ok(cookies_status_for(&path_manager.data_dir))
}

/// Shared helper: push a cookie header to the running sidecar via the
/// `set_cookies` protocol command. Surfaces the sidecar's error code on
/// failure so the UI can show a stable string.
async fn push_cookies_to_sidecar(
    sidecar: &SidecarManager,
    value: &str,
) -> Result<(), String> {
    let resp = sidecar
        .request("set_cookies", json!({ "cookies": value }))
        .await?;
    ensure_ok(&resp)?;
    Ok(())
}

/// Pure helper for [`clear_cookies`]: drop the plaintext `cookies.txt`,
/// then the credential-store entry. Extracted so integration tests can
/// verify both invariants without standing up a [`SidecarManager`].
///
/// Order is load-bearing. The file goes FIRST because
/// [`crate::migrate_cookies_from_file`] promotes any surviving cookies.txt
/// straight back into the keyring — at the next handshake, and sooner via
/// the UI's on-mount `migrate_cookies_now`. Clearing the keyring first and
/// then failing the file delete would leave exactly that resurrection set
/// up, with the user told the clear succeeded. Failing file-first instead
/// leaves both halves intact: consistent, and retryable.
///
/// The file is removed unconditionally, template scaffold included — a
/// bare template still flips [`cookies_status_with_keyring`] back to
/// `"file"`/`present: true`, so leaving it would report the cookies as
/// still configured. `NotFound` is success: keyring-only (no file) is the
/// steady state after migration.
pub(crate) fn clear_cookies_local(data_dir: &Path) -> Result<(), String> {
    let stale = data_dir.join(COOKIES_FILE_NAME);
    match std::fs::remove_file(&stale) {
        Ok(()) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => return Err(format!("remove {}: {e}", stale.display())),
    }
    crate::cookie_store::delete_cookies()
}

/// "清除 cookies" — wipe the JavDB session from every place it lives:
/// the plaintext file, the OS credential store, and the running sidecar's
/// in-memory handshake state.
///
/// The sidecar push is not optional either: the daemon keeps serving JavDB
/// fetches from the cookies it got at handshake time, so without it a
/// "cleared" session keeps working until the app restarts. An empty string
/// is the protocol's existing clear signal — no protocol change needed.
///
/// Returns the post-clear [`CookiesStatus`] (expected `storage: "none"`)
/// so the UI re-renders from one round trip instead of following up with
/// `migrate_cookies_now`.
///
/// The sidecar push is the one step allowed to fail loudly *without* meaning
/// "nothing was deleted": by then the file and the keyring entry are already
/// gone. A bare `?` here would report a total failure for what is really a
/// partial success, and the caller would tell the user their credentials are
/// still stored — the opposite of the truth, for an unrecoverable action. The
/// [`CLEARED_SIDECAR_STALE`] prefix lets the UI say what actually happened.
#[tauri::command]
pub async fn clear_cookies(
    sidecar: State<'_, SidecarManager>,
    path_manager: State<'_, PathManager>,
) -> Result<CookiesStatus, String> {
    clear_cookies_local(&path_manager.data_dir)?;
    if let Err(e) = push_cookies_to_sidecar(&sidecar, "").await {
        return Err(format!("{CLEARED_SIDECAR_STALE}: {e}"));
    }
    Ok(cookies_status_for(&path_manager.data_dir))
}

/// Stable error prefix: the stored cookies are gone, but the running sidecar
/// still holds the old session until the app restarts. Matched by the UI, so
/// changing it means changing `App.svelte`'s `clearCookies` too.
pub(crate) const CLEARED_SIDECAR_STALE: &str = "cookies_cleared_sidecar_stale";

/// Body of the generated cookies.txt scaffold. Inline instructions
/// only — no real cookies, ever. Stored as a Rust constant so the
/// audit (and the no-secret-in-source scan) sees it.
const COOKIES_TEMPLATE: &str = "# JavDBMagnet cookies.txt\n# ================================================\n#\n# 把你的 JavDB 登入 cookie 貼到本檔最後一行，存檔時請選 UTF-8 編碼。\n# 至少要包含這 2 個 cookie:\n#   _jdb_session=...   (登入 session)\n#   cf_clearance=...   (Cloudflare 通行證)\n#\n# === 方法 A: 瀏覽器 DevTools Network 分頁 (推薦) ===\n#   1. 用瀏覽器 (Edge / Chrome / Firefox 都可) 登入 https://javdb.com\n#   2. 按 F12 開啟 DevTools\n#   3. 切換到「Network」(網路) 分頁\n#   4. 按 F5 重新整理頁面\n#   5. 點清單最上面那筆 request (網址通常是 javdb.com/)\n#   6. 右側找到「Request Headers」找到 \"Cookie:\" 那行\n#   7. 複製整行值 (不要包含 \"Cookie: \" 前綴), 貼到本檔最後一行\n#\n# === 方法 B: Application 分頁 (更直觀但要拼接) ===\n#   1. F12 → Application → Storage → Cookies → https://javdb.com\n#   2. 找出 _jdb_session 與 cf_clearance 兩個欄位的 Value\n#   3. 自行拼成: _jdb_session=...; cf_clearance=...; locale=zh\n#\n# === 範例 (請把 XXX 換成你的真實值, 不要直接貼這行) ===\n# _jdb_session=XXX; cf_clearance=XXX; locale=zh\n#\n# === 安全提醒 ===\n#   - cookies.txt 含登入憑證, 請勿分享, 勿同步雲端\n#   - cf_clearance 約幾小時過期 → 重做上面任一方法更新即可\n#   - 失效徵兆: app 內按「開始擷取」看到「Cloudflare 阻擋」訊息\n#\n# === 在下面貼上你的 cookie 整行 ===\n\n";

/// Write a freshly-instructed cookies.txt scaffold into the data dir
/// so new users have something concrete to edit (instead of having to
/// know the schema). Refuses to overwrite an existing file — losing a
/// working cookies.txt would be far worse than failing the create
/// action. Caller is expected to refresh `get_cookies_status` after.
///
/// File is written UTF-8 without BOM so Cloudflare's parser doesn't
/// trip on a leading BOM byte.
pub(crate) fn write_cookies_template_to(data_dir: &std::path::Path) -> Result<(), String> {
    let path = data_dir.join(COOKIES_FILE_NAME);
    if path.exists() {
        return Err(
            "cookies.txt 已存在，建立範本前請先在資料目錄手動移除".to_string(),
        );
    }
    std::fs::create_dir_all(data_dir)
        .map_err(|e| format!("mkdir {}: {e}", data_dir.display()))?;
    // Bytes path: no BOM, ASCII+UTF-8 content as-is.
    std::fs::write(&path, COOKIES_TEMPLATE.as_bytes())
        .map_err(|e| format!("write {}: {e}", path.display()))?;
    Ok(())
}

#[tauri::command]
pub fn create_cookies_template(path_manager: State<PathManager>) -> Result<(), String> {
    write_cookies_template_to(&path_manager.data_dir)
}

/// Push the latest persisted settings to the running sidecar so this
/// session reflects the change without an app restart. Caller is the
/// frontend's settings editor; the settings have already been validated
/// + saved via `write_settings`. We always force `rd.api_token` to ""
/// in the outgoing payload as a belt-and-suspenders rule even though
/// `write_settings`/`read_settings` already enforce it.
#[tauri::command]
pub async fn update_sidecar_settings(
    sidecar: State<'_, SidecarManager>,
    settings: Value,
) -> Result<(), String> {
    let mut sanitized = settings;
    blank_rd_api_token(&mut sanitized);
    let resp = sidecar
        .request("update_settings", json!({ "settings": sanitized }))
        .await?;
    ensure_ok(&resp)?;
    Ok(())
}

/// Open the configured data directory in the OS file manager. Uses
/// `explorer.exe` directly so we don't need a new IPC capability for
/// `tauri-plugin-shell.open` — the call is Rust-side only.
#[tauri::command]
pub fn open_data_dir(path_manager: State<PathManager>) -> Result<(), String> {
    open_in_explorer(&path_manager.data_dir)
}

#[tauri::command]
pub fn open_logs_dir(path_manager: State<PathManager>) -> Result<(), String> {
    open_in_explorer(&path_manager.log_dir)
}

fn open_in_explorer(p: &std::path::Path) -> Result<(), String> {
    if !p.exists() {
        // Best-effort: create the dir so explorer has something to open.
        std::fs::create_dir_all(p)
            .map_err(|e| format!("mkdir {}: {e}", p.display()))?;
    }
    // `explorer.exe <path>` on Windows. Quoting is handled by the OS;
    // we pass the path as a single arg.
    #[cfg(target_os = "windows")]
    {
        std::process::Command::new("explorer.exe")
            .arg(p.as_os_str())
            .spawn()
            .map_err(|e| format!("spawn explorer: {e}"))?;
        Ok(())
    }
    #[cfg(not(target_os = "windows"))]
    {
        // Fallback for dev cross-checks. M7 targets Windows only.
        Err(format!(
            "open_in_explorer not implemented for this OS: {}",
            p.display()
        ))
    }
}

// ===========================================================================
// 115 Cloud QR login & ed2k offline download commands
// ===========================================================================

/// Maximum number of `handle_ids` allowed in a single `p115_add_offline` RPC.
/// Mirrors Python `MAX_P115_BATCH_SIZE`.
pub const MAX_P115_BATCH_SIZE: usize = 20;

/// Valid page range for `p115_task_list`.
pub const P115_TASK_LIST_MIN_PAGE: u32 = 1;
pub const P115_TASK_LIST_MAX_PAGE: u32 = 100;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115HasCookiesResult {
    pub present: bool,
}

fn p115_has_cookies_from(stored: Option<String>) -> P115HasCookiesResult {
    let present = matches!(stored, Some(ref s) if !s.is_empty());
    P115HasCookiesResult { present }
}

/// Query whether 115 cookies are stored in the OS keyring. Never returns the
/// cookie value to the frontend.
#[tauri::command]
pub async fn p115_has_cookies() -> Result<P115HasCookiesResult, String> {
    let stored = crate::p115_store::get_p115_cookies()?;
    Ok(p115_has_cookies_from(stored))
}

/// Maximum raw byte length accepted from a browser "Copy Cookie header" paste
/// before extracting the 4 required 115 keys (`UID`/`CID`/`SEID`/`KID`).
/// Extracted output is still strictly capped at `P115_COOKIES_MAX_BYTES` (2048B).
const P115_COOKIE_PASTE_MAX_BYTES: usize = 16 * 1024;

/// Preprocess a manually pasted browser `Cookie:` header for 115:
/// 1. Reject > 16 KiB or any control char (`\r`, `\n`, `\0`, `\t`, etc.).
/// 2. Strip optional case-insensitive `Cookie:` prefix.
/// 3. Extract only `UID`, `CID`, `SEID`, `KID` (dropping noisy browser cookies).
/// 4. Delegate final validation (2048B cap + numeric UID prefix) to
///    [`crate::p115_store::normalize_and_validate_p115_cookies`].
fn extract_and_validate_p115_cookie_paste(raw: &str) -> Result<String, String> {
    if raw.len() > P115_COOKIE_PASTE_MAX_BYTES || raw.chars().any(|c| c.is_control()) {
        return Err(crate::p115_store::P115_COOKIES_FORMAT_ERR.to_string());
    }
    let mut trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(crate::p115_store::P115_COOKIES_FORMAT_ERR.to_string());
    }
    if let Some(prefix) = trimmed.get(..7) {
        if prefix.eq_ignore_ascii_case("cookie:") {
            trimmed = trimmed[7..].trim();
        }
    }

    let mut uid: Option<&str> = None;
    let mut cid: Option<&str> = None;
    let mut seid: Option<&str> = None;
    let mut kid: Option<&str> = None;

    for segment in trimmed.split(';') {
        let segment = segment.trim();
        if segment.is_empty() {
            continue;
        }
        let Some((k, v)) = segment.split_once('=') else {
            continue;
        };
        let key = k.trim();
        let val = v.trim();
        match key {
            "UID" => uid = Some(val),
            "CID" => cid = Some(val),
            "SEID" => seid = Some(val),
            "KID" => kid = Some(val),
            _ => {}
        }
    }

    let (Some(uid), Some(cid), Some(seid), Some(kid)) = (uid, cid, seid, kid) else {
        return Err(crate::p115_store::P115_COOKIES_FORMAT_ERR.to_string());
    };
    let candidate = format!("UID={uid}; CID={cid}; SEID={seid}; KID={kid}");
    crate::p115_store::normalize_and_validate_p115_cookies(&candidate)
}

async fn p115_save_cookies_with<F, P, Fut>(
    raw_cookies: String,
    store_cookies: F,
    push_to_sidecar: P,
) -> Result<(), String>
where
    F: FnOnce(&str) -> Result<(), String>,
    P: FnOnce(String) -> Fut,
    Fut: std::future::Future<Output = Result<Value, String>>,
{
    let normalized = extract_and_validate_p115_cookie_paste(&raw_cookies)?;
    drop(raw_cookies);

    // Must persist to OS keyring first before pushing to sidecar memory.
    store_cookies(&normalized)?;

    let resp = push_to_sidecar(normalized).await?;
    ensure_ok(&resp)?;
    Ok(())
}

/// Manually save a pasted 115 browser Cookie header: extracts only the 4
/// required keys, persists to OS keyring first, pushes to sidecar memory, and
/// drops plaintext without returning any secret to the frontend.
#[tauri::command]
pub async fn p115_save_cookies(
    sidecar: State<'_, SidecarManager>,
    cookies: String,
) -> Result<(), String> {
    p115_save_cookies_with(
        cookies,
        crate::p115_store::set_p115_cookies,
        |normalized| async move {
            sidecar
                .request("p115_set_cookies", json!({ "cookies": normalized }))
                .await
        },
    )
    .await
}

/// Clear 115 cookies from the OS keyring and tear down the running sidecar's
/// in-memory 115 session.
#[tauri::command]
pub async fn p115_clear_cookies(sidecar: State<'_, SidecarManager>) -> Result<(), String> {
    crate::p115_store::delete_p115_cookies()?;
    let resp = sidecar
        .request("p115_set_cookies", json!({ "cookies": Value::Null }))
        .await?;
    ensure_ok(&resp)?;
    Ok(())
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct SehuatangCookiesStatus {
    pub present: bool,
    pub storage: String,
}

fn sehuatang_cookies_status_from(stored: Option<String>) -> SehuatangCookiesStatus {
    let present = matches!(stored, Some(ref s) if !s.is_empty());
    SehuatangCookiesStatus {
        present,
        storage: if present { "keyring" } else { "none" }.to_string(),
    }
}

/// Query whether Sehuatang cookies are stored in the OS keyring. Never
/// returns the cookie value to the frontend.
#[tauri::command]
pub async fn get_sehuatang_cookies_status() -> Result<SehuatangCookiesStatus, String> {
    let stored = crate::sehuatang_cookie_store::get_sehuatang_cookies()?;
    Ok(sehuatang_cookies_status_from(stored))
}

async fn save_sehuatang_cookies_with<F, P, Fut>(
    raw_cookies: String,
    store_cookies: F,
    push_to_sidecar: P,
) -> Result<SehuatangCookiesStatus, String>
where
    F: FnOnce(&str) -> Result<(), String>,
    P: FnOnce(String) -> Fut,
    Fut: std::future::Future<Output = Result<Value, String>>,
{
    let normalized =
        crate::sehuatang_cookie_store::normalize_and_validate_sehuatang_cookies(&raw_cookies)?;
    drop(raw_cookies);

    // Must persist to OS keyring first before pushing to sidecar memory.
    store_cookies(&normalized)?;

    let resp = push_to_sidecar(normalized).await?;
    ensure_ok(&resp)?;
    Ok(SehuatangCookiesStatus {
        present: true,
        storage: "keyring".to_string(),
    })
}

/// Save Sehuatang cookies to the OS keyring and push them to the running
/// sidecar's in-memory session.
#[tauri::command]
pub async fn save_sehuatang_cookies(
    sidecar: State<'_, SidecarManager>,
    cookies: String,
) -> Result<SehuatangCookiesStatus, String> {
    save_sehuatang_cookies_with(
        cookies,
        crate::sehuatang_cookie_store::set_sehuatang_cookies,
        |normalized| async move {
            sidecar
                .request("sehuatang_set_cookies", json!({ "cookies": normalized }))
                .await
        },
    )
    .await
}

pub(crate) const SEHUATANG_CLEARED_SIDECAR_STALE: &str = "sehuatang_cookies_cleared_sidecar_stale";

async fn clear_sehuatang_cookies_with<D, P, Fut>(
    delete_cookies: D,
    push_to_sidecar: P,
) -> Result<SehuatangCookiesStatus, String>
where
    D: FnOnce() -> Result<(), String>,
    P: FnOnce() -> Fut,
    Fut: std::future::Future<Output = Result<Value, String>>,
{
    delete_cookies()?;
    let push_res = match push_to_sidecar().await {
        Ok(resp) => ensure_ok(&resp),
        Err(e) => Err(e),
    };
    if let Err(e) = push_res {
        return Err(format!("{SEHUATANG_CLEARED_SIDECAR_STALE}: {e}"));
    }
    Ok(SehuatangCookiesStatus {
        present: false,
        storage: "none".to_string(),
    })
}

/// Clear Sehuatang cookies from the OS keyring and tear down the running
/// sidecar's in-memory Sehuatang session.
#[tauri::command]
pub async fn clear_sehuatang_cookies(
    sidecar: State<'_, SidecarManager>,
) -> Result<SehuatangCookiesStatus, String> {
    clear_sehuatang_cookies_with(crate::sehuatang_cookie_store::delete_sehuatang_cookies, || async {
        sidecar
            .request("sehuatang_set_cookies", json!({ "cookies": Value::Null }))
            .await
    })
    .await
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115QrStartResult {
    pub uid: String,
    pub time: i64,
    pub sign: String,
    pub qrcode: String,
}

fn parse_p115_qr_start(mut resp: Value) -> Result<P115QrStartResult, String> {
    ensure_ok(&resp)?;
    let qr = resp.get_mut("qr").map(Value::take).unwrap_or(Value::Null);
    serde_json::from_value(qr).map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn p115_qr_start(
    sidecar: State<'_, SidecarManager>,
) -> Result<P115QrStartResult, String> {
    let resp = sidecar.request("p115_qr_start", Value::Null).await?;
    parse_p115_qr_start(resp)
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115QrPollResult {
    pub status: String,
    #[serde(default)]
    pub raw_status: Option<i64>,
}

fn parse_p115_qr_poll(mut resp: Value) -> Result<P115QrPollResult, String> {
    ensure_ok(&resp)?;
    let poll = resp.get_mut("poll").map(Value::take).unwrap_or(Value::Null);
    serde_json::from_value(poll).map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn p115_qr_poll(
    sidecar: State<'_, SidecarManager>,
    uid: String,
    time: i64,
    sign: String,
) -> Result<P115QrPollResult, String> {
    let resp = sidecar
        .request(
            "p115_qr_poll",
            json!({ "uid": uid, "time": time, "sign": sign }),
        )
        .await?;
    parse_p115_qr_poll(resp)
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115LoginResult {
    pub logged_in: bool,
    pub uid_masked: String,
    pub app: String,
}

/// Internal sidecar response shape for `p115_qr_exchange`. `cookie_header` is
/// consumed in Rust only and dropped before returning [`P115LoginResult`].
#[derive(Deserialize)]
struct P115QrExchangePayload {
    cookie_header: String,
    #[serde(default)]
    uid_masked: String,
    #[serde(default)]
    app: String,
}

fn validate_p115_qr_complete_args(uid: &str, app: &str) -> Result<(), String> {
    if uid.trim().is_empty() || !crate::settings::ALLOWED_P115_QR_APPS.contains(&app) {
        return Err("bad_request".to_string());
    }
    Ok(())
}

/// Core completion sequence for [`p115_qr_complete`]:
/// 1. Parse sidecar's pure exchange response.
/// 2. Validate & normalize `cookie_header`.
/// 3. Write to OS keyring FIRST — if this fails, do NOT push to sidecar.
/// 4. Only after keyring write succeeds, push normalized cookies to sidecar.
/// 5. Drop plaintext cookies and return masked login metadata only.
async fn finalize_p115_qr_exchange<F, P, Fut>(
    mut exchange_resp: Value,
    requested_app: &str,
    store_cookies: F,
    push_to_sidecar: P,
) -> Result<P115LoginResult, String>
where
    F: FnOnce(&str) -> Result<(), String>,
    P: FnOnce(String) -> Fut,
    Fut: std::future::Future<Output = Result<Value, String>>,
{
    ensure_ok(&exchange_resp)?;
    let exchange_val = exchange_resp
        .get_mut("exchange")
        .map(Value::take)
        .unwrap_or(Value::Null);
    let payload: P115QrExchangePayload =
        serde_json::from_value(exchange_val).map_err(|e| e.to_string())?;

    let normalized = crate::p115_store::normalize_and_validate_p115_cookies(&payload.cookie_header)?;
    drop(payload.cookie_header);

    // Must succeed before updating sidecar memory to prevent keyring/memory split.
    store_cookies(&normalized)?;

    let set_resp = push_to_sidecar(normalized).await?;
    ensure_ok(&set_resp)?;

    let resolved_app = if payload.app.is_empty() {
        requested_app.to_string()
    } else {
        payload.app
    };
    Ok(P115LoginResult {
        logged_in: true,
        uid_masked: payload.uid_masked,
        app: resolved_app,
    })
}

async fn p115_qr_complete_with<F>(
    sidecar: &SidecarManager,
    uid: String,
    app: String,
    store_cookies: F,
) -> Result<P115LoginResult, String>
where
    F: FnOnce(&str) -> Result<(), String>,
{
    validate_p115_qr_complete_args(&uid, &app)?;
    let exchange_resp = sidecar
        .request("p115_qr_exchange", json!({ "uid": uid, "app": app }))
        .await?;
    finalize_p115_qr_exchange(exchange_resp, &app, store_cookies, |cookies| async move {
        let res = sidecar
            .request("p115_set_cookies", json!({ "cookies": cookies }))
            .await;
        // `cookies` drops at the end of this async block.
        res
    })
    .await
}

/// Complete QR login: exchange token for cookies in sidecar, persist to OS
/// keyring, sync to sidecar memory, drop plaintext, and return masked metadata.
#[tauri::command]
pub async fn p115_qr_complete(
    sidecar: State<'_, SidecarManager>,
    uid: String,
    app: String,
) -> Result<P115LoginResult, String> {
    p115_qr_complete_with(&sidecar, uid, app, crate::p115_store::set_p115_cookies).await
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115SessionStatus {
    pub valid: bool,
    #[serde(default)]
    pub uid_masked: String,
    #[serde(default)]
    pub has_sign: bool,
}

fn parse_p115_check_session(mut resp: Value) -> Result<P115SessionStatus, String> {
    ensure_ok(&resp)?;
    let session = resp
        .get_mut("session")
        .map(Value::take)
        .unwrap_or(Value::Null);
    serde_json::from_value(session).map_err(|e| e.to_string())
}

#[tauri::command]
pub async fn p115_check_session(
    sidecar: State<'_, SidecarManager>,
) -> Result<P115SessionStatus, String> {
    let resp = sidecar.request("p115_check_session", Value::Null).await?;
    parse_p115_check_session(resp)
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct Ed2kRow {
    pub handle_id: String,
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub size_bytes: u64,
    #[serde(default)]
    pub ed2k_redacted: String,
    #[serde(default)]
    pub deduped: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct RegisterEd2kResult {
    pub registered: Vec<Ed2kRow>,
    pub invalid: Vec<String>,
}

fn parse_p115_register_ed2k(mut resp: Value) -> Result<RegisterEd2kResult, String> {
    ensure_ok(&resp)?;
    let registered: Vec<Ed2kRow> = match resp.get_mut("registered").map(Value::take) {
        Some(v) => serde_json::from_value(v).map_err(|e| e.to_string())?,
        None => Vec::new(),
    };
    let invalid: Vec<String> = match resp.get_mut("invalid").map(Value::take) {
        Some(v) => serde_json::from_value(v).map_err(|e| e.to_string())?,
        None => Vec::new(),
    };
    Ok(RegisterEd2kResult { registered, invalid })
}

#[tauri::command]
pub async fn p115_register_ed2k(
    sidecar: State<'_, SidecarManager>,
    links: Vec<String>,
) -> Result<RegisterEd2kResult, String> {
    let resp = sidecar
        .request("p115_register_ed2k", json!({ "links": links }))
        .await?;
    parse_p115_register_ed2k(resp)
}

fn parse_p115_forget_ed2k(resp: &Value) -> Result<u64, String> {
    ensure_ok(resp)?;
    Ok(resp.get("forgot").and_then(|n| n.as_u64()).unwrap_or(0))
}

#[tauri::command]
pub async fn p115_forget_ed2k(
    sidecar: State<'_, SidecarManager>,
    handle_ids: Option<Vec<String>>,
) -> Result<u64, String> {
    let payload = match handle_ids {
        Some(ids) => json!({ "handle_ids": ids }),
        None => json!({ "handle_ids": Value::Null }),
    };
    let resp = sidecar.request("p115_forget_ed2k", payload).await?;
    parse_p115_forget_ed2k(&resp)
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115OfflineItemResult {
    pub handle_id: String,
    pub status: String,
    #[serde(default)]
    pub info_hash: String,
    #[serde(default)]
    pub errcode: i64,
    #[serde(default)]
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct P115AddOfflineResult {
    #[serde(default)]
    pub results: Vec<P115OfflineItemResult>,
    #[serde(default)]
    pub unknown_handles: Vec<String>,
    #[serde(default)]
    pub circuit_break: Option<String>,
}

fn parse_p115_add_offline(mut resp: Value) -> Result<P115AddOfflineResult, String> {
    ensure_ok(&resp)?;
    let batch = resp.get_mut("batch").map(Value::take).unwrap_or(Value::Null);
    serde_json::from_value(batch).map_err(|e| e.to_string())
}

async fn p115_add_offline_with(
    sidecar: &SidecarManager,
    handle_ids: Vec<String>,
    wp_path_id: Option<String>,
) -> Result<P115AddOfflineResult, String> {
    if handle_ids.is_empty() || handle_ids.len() > MAX_P115_BATCH_SIZE {
        return Err("bad_request".to_string());
    }
    if let Some(ref wp) = wp_path_id {
        if !wp.is_empty()
            && (wp.len() > crate::settings::MAX_P115_WP_PATH_ID_LEN
                || !wp.bytes().all(|b| b.is_ascii_digit()))
        {
            return Err("bad_request".to_string());
        }
    }
    let mut payload = json!({ "handle_ids": handle_ids });
    if let Some(wp) = wp_path_id {
        payload["wp_path_id"] = json!(wp);
    }
    let resp = sidecar.request("p115_add_offline", payload).await?;
    parse_p115_add_offline(resp)
}

#[tauri::command]
pub async fn p115_add_offline(
    sidecar: State<'_, SidecarManager>,
    handle_ids: Vec<String>,
    wp_path_id: Option<String>,
) -> Result<P115AddOfflineResult, String> {
    p115_add_offline_with(&sidecar, handle_ids, wp_path_id).await
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct P115TaskItem {
    #[serde(default)]
    pub info_hash: String,
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub size_bytes: u64,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub raw_status: i64,
    #[serde(default)]
    pub percent_done: f64,
    #[serde(default)]
    pub file_id: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct P115TaskListResult {
    #[serde(default)]
    pub page: u32,
    #[serde(default)]
    pub page_count: u32,
    #[serde(default)]
    pub count: u64,
    #[serde(default)]
    pub tasks: Vec<P115TaskItem>,
}

fn parse_p115_task_list(mut resp: Value) -> Result<P115TaskListResult, String> {
    ensure_ok(&resp)?;
    let task_list = resp
        .get_mut("task_list")
        .map(Value::take)
        .unwrap_or(Value::Null);
    serde_json::from_value(task_list).map_err(|e| e.to_string())
}

async fn p115_task_list_with(
    sidecar: &SidecarManager,
    page: Option<u32>,
) -> Result<P115TaskListResult, String> {
    let page = page.unwrap_or(P115_TASK_LIST_MIN_PAGE);
    if !(P115_TASK_LIST_MIN_PAGE..=P115_TASK_LIST_MAX_PAGE).contains(&page) {
        return Err("bad_request".to_string());
    }
    let resp = sidecar
        .request("p115_task_list", json!({ "page": page }))
        .await?;
    parse_p115_task_list(resp)
}

#[tauri::command]
pub async fn p115_task_list(
    sidecar: State<'_, SidecarManager>,
    page: Option<u32>,
) -> Result<P115TaskListResult, String> {
    p115_task_list_with(&sidecar, page).await
}

#[cfg(test)]
mod tests_task_contracts {
    use super::*;

    #[test]
    fn check_candidate_token_rejects_before_the_sidecar_sees_it() {
        assert_eq!(check_candidate_token(""), Err("rd_no_token".to_string()));
        let long = "A".repeat(256);
        for bad in ["abc-123", "abc 123", "abc\n", "ＡＢＣ123", long.as_str()] {
            assert_eq!(
                check_candidate_token(bad),
                Err("rd_token_format_invalid".to_string()),
                "for {bad:?}",
            );
        }
        assert_eq!(check_candidate_token("ABC123def456"), Ok(()));
    }

    #[test]
    fn settings_push_body_never_carries_the_rd_token() {
        let body = settings_push_body(json!({
            "rd": {"api_token": "LEAKABLE", "file_pick": "smart"},
            "ui": {"theme": "dark"},
        }));
        assert_eq!(body["settings"]["rd"]["api_token"], json!(""));
        assert_eq!(body["settings"]["rd"]["file_pick"], json!("smart"));
        assert_eq!(body["settings"]["ui"]["theme"], json!("dark"));
    }

    // Drives the command body with a dead sidecar: a malformed token must be
    // refused before any request, while a well-formed one does reach the
    // sidecar (and fails there). Dropping the pre-check turns the first
    // assertion into "sidecar is dead: ...".
    #[test]
    fn rd_test_token_refuses_malformed_token_before_any_request() {
        let sidecar = SidecarManager::dead_for_tests("unit test");
        let run = |token: &str| {
            tauri::async_runtime::block_on(rd_test_token_with(&sidecar, token.to_string()))
                .map(|_| ())
        };
        assert_eq!(run("abc-123"), Err("rd_token_format_invalid".to_string()));
        assert_eq!(run(""), Err("rd_no_token".to_string()));
        assert_eq!(run("ABC123def456"), Err("sidecar is dead: unit test".to_string()));
    }

    #[test]
    fn read_legacy_env_reads_the_file_and_reports_a_missing_one() {
        let dir = std::env::temp_dir().join(format!(
            "javdbmagnet-read-env-{}-{}",
            std::process::id(),
            line!()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let env_file = dir.join(legacy_import::LEGACY_ENV_FILE);
        std::fs::write(&env_file, "RD_FILE_PICK=smart\n").unwrap();

        let got = tauri::async_runtime::block_on(read_legacy_env(&dir));
        assert_eq!(got, Ok("RD_FILE_PICK=smart\n".to_string()));

        std::fs::remove_file(&env_file).unwrap();
        let missing = tauri::async_runtime::block_on(read_legacy_env(&dir));
        assert!(missing.is_err(), "missing .env must be an error, got {missing:?}");
        std::fs::remove_dir(&dir).unwrap();
    }

    #[test]
    fn push_imported_settings_reports_a_failed_push_as_a_warning() {
        let sidecar = SidecarManager::dead_for_tests("unit test");
        let mut report = LegacyImportReport::default();
        tauri::async_runtime::block_on(push_imported_settings(
            &sidecar,
            json!({"rd": {"api_token": "", "file_pick": "smart"}}),
            &mut report,
        ));
        assert_eq!(
            report.warnings,
            vec!["sidecar update_settings: sidecar is dead: unit test".to_string()],
        );
    }

    #[test]
    fn settings_push_warning_reports_only_failures() {
        assert_eq!(settings_push_warning(Ok(json!({"ok": true}))), None);
        assert_eq!(
            settings_push_warning(Ok(json!({"ok": false, "error": {"code": "bad_request"}}))),
            Some("sidecar update_settings: bad_request".to_string()),
        );
        assert_eq!(
            settings_push_warning(Err("sidecar is dead".to_string())),
            Some("sidecar update_settings: sidecar is dead".to_string()),
        );
    }

    #[test]
    fn rd_link_deserializes_completed_payload_with_error_entry() {
        let links: Vec<RdLink> = serde_json::from_value(json!([
            {
                "original": "https://l/ok",
                "download": "https://dl/ok",
                "filename": "ok.mp4",
                "filesize": 123,
                "streamable": 1
            },
            {
                "original": "https://l/fail",
                "download": "",
                "filename": "",
                "filesize": 0,
                "streamable": 0,
                "error": "HTTP 503: gone"
            }
        ]))
        .unwrap();

        assert_eq!(links.len(), 2);
        assert_eq!(links[0].download, "https://dl/ok");
        assert_eq!(links[1].download, "");
        assert_eq!(links[1].filename, "");
        assert_eq!(links[1].filesize, 0);
        assert_eq!(links[1].streamable, 0);
        assert_eq!(links[1].error.as_deref(), Some("HTTP 503: gone"));
    }

    #[test]
    fn resolved_magnets_response_preserves_sidecar_error_code() {
        let resp = json!({
            "ok": false,
            "error": {
                "code": "unknown_handle",
                "message": "missing handle"
            }
        });

        let err = resolved_magnets_from_response(&resp).unwrap_err();
        assert_eq!(err, "unknown_handle");
    }

    #[test]
    fn resolved_magnets_counts_malformed_entries_as_unknown() {
        let resp = json!({
            "ok": true,
            "magnets": [
                {"handle_id": "h-1", "magnet": "magnet:?xt=urn:btih:aaa"},
                {"handle_id": "h-2"},
                {"handle_id": "h-3", "magnet": 42},
                {"handle_id": "h-4", "magnet": "   "}
            ],
            "unknown": ["h-stale"]
        });

        let (lines, unknown) = resolved_magnets_from_response(&resp).unwrap();
        assert_eq!(lines, vec!["magnet:?xt=urn:btih:aaa".to_string()]);
        assert_eq!(unknown, 4);
    }

    #[test]
    fn parse_rd_user_extracts_user_and_propagates_error_code() {
        let info = parse_rd_user(json!({
            "ok": true,
            "user": { "username": "alice", "type": "premium", "expiration": "2027-01-01", "points": 42 }
        }))
        .unwrap();
        assert_eq!(info.username, "alice");
        assert_eq!(info.r#type, "premium");
        assert_eq!(info.points, 42);

        let err = parse_rd_user(json!({
            "ok": false,
            "error": { "code": "bad_token" }
        }))
        .unwrap_err();
        assert_eq!(err, "bad_token");
    }

    #[test]
    fn take_rd_links_handles_missing_and_present_arrays() {
        let mut missing = json!({ "ok": true });
        assert!(take_rd_links(&mut missing).unwrap().is_empty());

        let mut present = json!({
            "ok": true,
            "links": [
                { "original": "o", "download": "d", "filename": "f.mp4", "filesize": 10, "streamable": 1 }
            ]
        });
        let links = take_rd_links(&mut present).unwrap();
        assert_eq!(links.len(), 1);
        assert_eq!(links[0].download, "d");
    }

    fn temp_dir(tag: &str) -> PathBuf {
        use std::sync::atomic::{AtomicUsize, Ordering};
        static COUNTER: AtomicUsize = AtomicUsize::new(0);
        let id = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!(
            "javdbmagnet-{tag}-{}-{}",
            std::process::id(),
            id
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn parse_fetch_javdb_response_handles_ok_missing_result_and_errors() {
        let ok_res = parse_fetch_javdb_response(json!({
            "ok": true,
            "result": { "code": "ABC-123", "magnets": [] }
        }))
        .unwrap();
        assert_eq!(ok_res["code"], json!("ABC-123"));

        let ok_null = parse_fetch_javdb_response(json!({ "ok": true })).unwrap();
        assert_eq!(ok_null, Value::Null);

        let err_msg = parse_fetch_javdb_response(json!({
            "ok": false,
            "error": { "code": "cloudflare_block", "message": "WAF blocked" }
        }))
        .unwrap_err();
        assert_eq!(err_msg, "WAF blocked");

        let err_fallback = parse_fetch_javdb_response(json!({ "ok": false })).unwrap_err();
        assert_eq!(err_fallback, "unknown error");
    }

    #[test]
    fn extract_resolved_magnet_validates_ok_and_string_field() {
        let m = extract_resolved_magnet(json!({
            "ok": true,
            "magnet": "magnet:?xt=urn:btih:1234"
        }))
        .unwrap();
        assert_eq!(m, "magnet:?xt=urn:btih:1234");

        for bad in [
            json!({ "ok": true }),
            json!({ "ok": true, "magnet": null }),
            json!({ "ok": true, "magnet": 99 }),
        ] {
            assert_eq!(
                extract_resolved_magnet(bad).unwrap_err(),
                "response missing magnet field"
            );
        }

        assert_eq!(
            extract_resolved_magnet(json!({
                "ok": false,
                "error": { "code": "unknown_handle" }
            }))
            .unwrap_err(),
            "unknown_handle"
        );
    }

    #[test]
    fn parse_register_magnets_response_parses_defaults_and_errors() {
        let res = parse_register_magnets_response(json!({
            "ok": true,
            "registered": [
                { "handle_id": "h-1", "magnet_redacted": "magnet:?xt=...1" },
                { "handle_id": "h-2", "magnet_redacted": "magnet:?xt=...2", "name": "SNOS-192", "deduped": true }
            ],
            "invalid": ["not-a-magnet"]
        }))
        .unwrap();
        assert_eq!(res.registered.len(), 2);
        assert_eq!(res.registered[0].name, "");
        assert!(!res.registered[0].deduped);
        assert_eq!(res.registered[1].name, "SNOS-192");
        assert!(res.registered[1].deduped);
        assert_eq!(res.invalid, vec!["not-a-magnet"]);

        let empty = parse_register_magnets_response(json!({ "ok": true })).unwrap();
        assert!(empty.registered.is_empty());
        assert!(empty.invalid.is_empty());

        let err = parse_register_magnets_response(json!({
            "ok": false,
            "error": { "code": "bad_request" }
        }))
        .unwrap_err();
        assert_eq!(err, "bad_request");

        assert!(parse_register_magnets_response(json!({
            "ok": true,
            "registered": [123]
        }))
        .is_err());
    }

    #[test]
    fn parse_forget_magnets_response_handles_counts_missing_and_errors() {
        assert_eq!(
            parse_forget_magnets_response(&json!({ "ok": true, "forgot": 7 })).unwrap(),
            7
        );
        assert_eq!(
            parse_forget_magnets_response(&json!({ "ok": true })).unwrap(),
            0
        );
        assert_eq!(
            parse_forget_magnets_response(&json!({
                "ok": false,
                "error": { "code": "bad_request" }
            }))
            .unwrap_err(),
            "bad_request"
        );
    }

    #[test]
    fn prepare_rd_links_clipboard_trims_filters_and_counts() {
        assert!(prepare_rd_links_clipboard(&[]).is_none());
        assert!(prepare_rd_links_clipboard(&["  ".into(), "\n\t".into()]).is_none());

        let (joined, count) = prepare_rd_links_clipboard(&[
            "  https://dl/1  ".into(),
            "".into(),
            "   ".into(),
            "\thttps://dl/2\n".into(),
        ])
        .expect("non-empty links");
        assert_eq!(count, 2);
        assert_eq!(joined, "https://dl/1\nhttps://dl/2");
    }

    #[test]
    fn rd_send_helpers_build_payload_and_parse_completed_or_pending() {
        let opts = RdSendOptions {
            strategy: Some("largest".into()),
            min_size_mb: Some(750),
            cache_wait: Some(30),
            code: Some("SNOS-192".into()),
            size_label: Some("4.5GB".into()),
        };
        let payload = build_rd_send_payload("h-9", &opts);
        assert_eq!(
            payload,
            json!({
                "handle_id": "h-9",
                "strategy": "largest",
                "min_size_mb": 750,
                "cache_wait": 30
            })
        );

        let completed = parse_rd_send_response(
            json!({
                "ok": true,
                "status": "completed",
                "torrent_id": "T-1",
                "name": "movie.mp4",
                "links": [{ "original": "o", "download": "d", "filename": "movie.mp4" }]
            }),
            RdSendOptions::default(),
        )
        .unwrap();
        match completed {
            ParsedRdSend::Completed(RdSendOutcome::Completed {
                torrent_id,
                name,
                links,
            }) => {
                assert_eq!(torrent_id, "T-1");
                assert_eq!(name, "movie.mp4");
                assert_eq!(links.len(), 1);
            }
            _ => panic!("expected Completed"),
        }

        let pending = parse_rd_send_response(
            json!({
                "ok": true,
                "status": "pending",
                "torrent_id": "T-2",
                "name": "slow.mp4",
                "rd_status": "downloading",
                "progress": 62.5
            }),
            opts,
        )
        .unwrap();
        match pending {
            ParsedRdSend::Pending {
                outcome:
                    RdSendOutcome::Pending {
                        torrent_id,
                        name,
                        rd_status,
                        progress,
                    },
                entry,
            } => {
                assert_eq!(torrent_id, "T-2");
                assert_eq!(name, "slow.mp4");
                assert_eq!(rd_status, "downloading");
                assert!((progress - 62.5).abs() < 1e-6);
                assert_eq!(entry.code, "SNOS-192");
                assert_eq!(entry.size_label, "4.5GB");
                assert_eq!(entry.strategy, "smart");
            }
            _ => panic!("expected Pending"),
        }
    }

    #[test]
    fn parse_rd_check_response_handles_completed_missing_pending_and_err() {
        match parse_rd_check_response(
            json!({
                "ok": true,
                "status": "completed",
                "name": "done.mp4",
                "links": [{ "original": "o", "download": "d", "filename": "done.mp4" }]
            }),
            "T-1".into(),
        )
        .unwrap()
        {
            RdCheckOutcome::Completed {
                torrent_id,
                name,
                links,
            } => {
                assert_eq!(torrent_id, "T-1");
                assert_eq!(name, "done.mp4");
                assert_eq!(links.len(), 1);
            }
            other => panic!("expected Completed, got {other:?}"),
        }

        match parse_rd_check_response(json!({ "ok": true, "status": "missing" }), "T-2".into())
            .unwrap()
        {
            RdCheckOutcome::Missing { torrent_id } => assert_eq!(torrent_id, "T-2"),
            other => panic!("expected Missing, got {other:?}"),
        }

        match parse_rd_check_response(
            json!({ "ok": true, "status": "pending", "rd_status": "queued" }),
            "T-3".into(),
        )
        .unwrap()
        {
            RdCheckOutcome::Pending {
                torrent_id,
                name,
                rd_status,
                progress,
            } => {
                assert_eq!(torrent_id, "T-3");
                assert_eq!(name, "");
                assert_eq!(rd_status, "queued");
                assert_eq!(progress, 0.0);
            }
            other => panic!("expected Pending, got {other:?}"),
        }

        assert_eq!(
            parse_rd_check_response(
                json!({ "ok": false, "error": { "code": "rd_no_token" } }),
                "T-4".into()
            )
            .unwrap_err(),
            "rd_no_token"
        );
    }

    #[test]
    fn merge_and_clamp_settings_value_clamps_and_blanks_token() {
        let mut patch = Map::new();
        patch.insert(
            "rd".into(),
            json!({
                "api_token": "INJECTED",
                "cache_wait_seconds": 1,
                "min_size_mb": 5_000_000,
                "file_pick": "largest"
            }),
        );
        let merged = merge_and_clamp_settings_value(
            Some(json!({
                "version": 1,
                "ui": { "theme": "dark", "scale": "1.25" },
                "rd": { "api_token": "OLD", "file_pick": "smart", "min_size_mb": 500, "cache_wait_seconds": 15 }
            })),
            &patch,
        );
        assert_eq!(merged["rd"]["api_token"], json!(""));
        assert_eq!(merged["rd"]["cache_wait_seconds"], json!(5));
        assert_eq!(merged["rd"]["min_size_mb"], json!(1_000_000));
        assert_eq!(merged["rd"]["file_pick"], json!("largest"));
        assert_eq!(merged["ui"]["theme"], json!("dark"));

        // Non-deserializable existing settings still applies patch & blanks token.
        let mut high_patch = Map::new();
        high_patch.insert("rd".into(), json!({ "cache_wait_seconds": 9999 }));
        let fallback_default = merge_and_clamp_settings_value(None, &high_patch);
        assert_eq!(fallback_default["rd"]["cache_wait_seconds"], json!(300));
        assert_eq!(fallback_default["rd"]["api_token"], json!(""));
    }

    #[test]
    fn legacy_import_validators_and_blocks_handle_happy_and_error_paths() {
        assert_eq!(
            preview_legacy_import("   ".into()).unwrap_err(),
            "source_dir is empty"
        );

        let src = temp_dir("legacy-src");
        let data = temp_dir("legacy-data");

        assert_eq!(
            validate_legacy_source("  ", &data).unwrap_err(),
            "source_dir is empty"
        );
        assert!(
            validate_legacy_source(&src.join("missing").to_string_lossy(), &data)
                .unwrap_err()
                .contains("not a directory")
        );
        assert_eq!(
            validate_legacy_source(&data.to_string_lossy(), &data).unwrap_err(),
            "source_dir must not be the app data directory"
        );
        assert_eq!(
            validate_legacy_source(&format!("  {}  ", src.display()), &data).unwrap(),
            src
        );

        let prev = preview_legacy_import(src.to_string_lossy().into_owned()).unwrap();
        assert!(prev.source_dir_valid);
        assert!(!prev.env_present);

        // cookies block: copy + same-path refusal + missing source warning
        std::fs::write(src.join("cookies.txt"), "_jdb_session=test\n").unwrap();
        let mut report = LegacyImportReport::default();
        import_cookies_block(&data, &src, &mut report);
        assert!(report.cookies_imported);
        assert!(data.join("cookies.txt").exists());
        assert!(report.warnings.iter().any(|w| w.contains("restart")));

        let mut same_report = LegacyImportReport::default();
        import_cookies_block(&data, &data, &mut same_report);
        assert!(!same_report.cookies_imported);
        assert!(same_report.warnings.iter().any(|w| w.contains("same path")));

        // pending block: merges & skips duplicates; corrupt file warns
        std::fs::write(
            src.join("pending_torrents.json"),
            json!([
                { "torrent_id": "T1", "code": "ABC-1", "magnet": "magnet:?xt=urn:btih:leak" },
                { "torrent_id": "T1", "code": "ABC-dup" }
            ])
            .to_string(),
        )
        .unwrap();
        import_pending_block(&data, &src, &mut report);
        assert_eq!(report.pending_imported, 1);
        assert_eq!(report.pending_skipped, 1);
        assert_eq!(pending::load(&data).unwrap().len(), 1);

        let empty_src = temp_dir("legacy-empty");
        let mut missing_report = LegacyImportReport::default();
        import_pending_block(&data, &empty_src, &mut missing_report);
        assert!(missing_report
            .warnings
            .iter()
            .any(|w| w.contains("read pending JSON failed")));

        // import_pending_block_with_store merges under the store's lock and
        // updates both the in-memory cache and disk without losing existing entries.
        let store = PendingStore::new(data.clone());
        store
            .add(PendingEntry::new(
                "T-LIVE".into(),
                "LIVE-1".into(),
                "live".into(),
                "1GB".into(),
                "smart".into(),
            ))
            .unwrap();
        let src2 = temp_dir("legacy-src2");
        std::fs::write(
            src2.join("pending_torrents.json"),
            json!([{ "torrent_id": "T2", "code": "ABC-2" }]).to_string(),
        )
        .unwrap();
        let mut store_report = LegacyImportReport::default();
        import_pending_block_with_store(&store, &src2, &mut store_report);
        assert_eq!(store_report.pending_imported, 1);
        let list = store.list().unwrap();
        assert_eq!(list.len(), 3);
        assert!(list.iter().any(|e| e.torrent_id == "T-LIVE"));
        assert!(list.iter().any(|e| e.torrent_id == "T2"));
    }

    #[test]
    fn err_code_ensure_ok_and_str_field_cover_malformed_shapes() {
        assert_eq!(_err_code(&json!({})), "unknown");
        assert_eq!(_err_code(&json!({ "error": { "code": 123 } })), "unknown");
        assert!(ensure_ok(&json!({ "ok": true })).is_ok());
        assert_eq!(ensure_ok(&json!({ "ok": "true" })).unwrap_err(), "unknown");
        assert_eq!(str_field(&json!({ "a": 42 }), "a"), "");
        assert_eq!(str_field(&json!({ "a": "ok" }), "a"), "ok");
    }

    fn sample_pending(id: &str) -> crate::pending::PendingEntry {
        crate::pending::PendingEntry::new(
            id.to_string(),
            "SNOS-192".to_string(),
            "name".to_string(),
            "5.67GB, 5個文件".to_string(),
            "smart".to_string(),
        )
    }

    #[test]
    fn pending_list_blocking_rereads_disk_after_external_write() {
        let dir = temp_dir("pending-list-reread");
        let store = PendingStore::new(dir.clone());
        store.add(sample_pending("A")).unwrap();

        crate::pending::save(&dir, &[sample_pending("A"), sample_pending("EXT")]).unwrap();

        let entries = pending_list_blocking(&store).unwrap();
        assert_eq!(entries.len(), 2);
        assert!(entries.iter().any(|e| e.torrent_id == "EXT"));
    }

    #[test]
    fn pending_list_blocking_then_add_does_not_resurrect_externally_removed_entry() {
        let dir = temp_dir("pending-list-no-resurrect");
        let store = PendingStore::new(dir.clone());
        store.add(sample_pending("A")).unwrap();
        store.add(sample_pending("B")).unwrap();

        crate::pending::save(&dir, &[sample_pending("A")]).unwrap();

        let listed = pending_list_blocking(&store).unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].torrent_id, "A");

        store.add(sample_pending("C")).unwrap();

        let on_disk = crate::pending::load(&dir).unwrap();
        let ids: std::collections::HashSet<String> =
            on_disk.into_iter().map(|e| e.torrent_id).collect();
        assert_eq!(
            ids,
            std::collections::HashSet::from(["A".to_string(), "C".to_string()])
        );
    }

    #[test]
    fn pending_list_blocking_propagates_oversized_error() {
        let dir = temp_dir("pending-list-oversized");
        let store = PendingStore::new(dir.clone());
        let oversized = vec![b' '; 4 * 1024 * 1024 + 1024];
        std::fs::write(dir.join("pending_torrents.json"), oversized).unwrap();

        let err = pending_list_blocking(&store).expect_err("oversized file must fail");
        assert!(err.contains("exceeds max size"), "unexpected error: {err}");
    }

    #[test]
    fn pending_list_blocking_concurrent_with_adds_never_loses_entries() {
        use std::sync::Arc;
        use std::thread;

        let dir = temp_dir("pending-list-concurrent");
        let store = Arc::new(PendingStore::new(dir.clone()));

        let mut handles = Vec::new();
        for i in 0..8 {
            let s = Arc::clone(&store);
            handles.push(thread::spawn(move || {
                s.add(sample_pending(&format!("T{i}"))).unwrap();
            }));
        }
        for _ in 0..8 {
            let s = Arc::clone(&store);
            handles.push(thread::spawn(move || {
                for _ in 0..10 {
                    let _ = pending_list_blocking(&s).unwrap();
                }
            }));
        }
        for h in handles {
            h.join().unwrap();
        }

        assert_eq!(crate::pending::load(&dir).unwrap().len(), 8);
        assert_eq!(pending_list_blocking(&store).unwrap().len(), 8);
    }
}

#[cfg(test)]
mod tests_m7b {
    use super::*;
    use std::env;
    use std::fs;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn temp_dir() -> std::path::PathBuf {
        static COUNTER: AtomicUsize = AtomicUsize::new(0);
        let id = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir = env::temp_dir().join(format!(
            "javdbmagnet-cookies-test-{}-{}",
            std::process::id(),
            id
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn cookies_status_missing_file_and_no_keyring() {
        // Drive the keyring-injected helper so tests are deterministic on
        // a developer machine that has a real entry stored.
        let d = temp_dir();
        let s = cookies_status_with_keyring(&d, false);
        assert!(!s.present);
        assert_eq!(s.size_bytes, 0);
        assert!(s.modified_iso.is_none());
        assert_eq!(s.storage, "none");
        // path is still echoed so the UI can show "expected at ..."
        assert!(s.path.contains("cookies.txt"));
    }

    #[test]
    fn cookies_status_missing_file_but_keyring_populated() {
        // File migrated to the credential store, plaintext removed. The
        // status must still report present=true so the UI doesn't tell the
        // user to re-paste cookies they already have.
        let d = temp_dir();
        let s = cookies_status_with_keyring(&d, true);
        assert!(s.present);
        assert_eq!(s.storage, "keyring");
        assert!(s.modified_iso.is_none(), "keyring entries have no mtime");
        assert_eq!(s.size_bytes, 0);
    }

    #[test]
    fn cookies_status_file_overrides_keyring() {
        // If both file and keyring have cookies (e.g. user just pasted
        // fresh cookies before the next migration), report the file —
        // that's the user's most recent intent and the next handshake
        // will migrate it.
        let d = temp_dir();
        let path = d.join(COOKIES_FILE_NAME);
        fs::write(&path, "_jdb_session=new; cf_clearance=fresh\n").unwrap();
        let s = cookies_status_with_keyring(&d, true);
        assert!(s.present);
        assert_eq!(s.storage, "file");
        assert!(s.size_bytes > 0);
    }

    #[test]
    fn cookies_status_present_file() {
        let d = temp_dir();
        let path = d.join(COOKIES_FILE_NAME);
        fs::write(&path, "# domain\tdummy\tplaceholder=1\n").unwrap();
        let s = cookies_status_with_keyring(&d, false);
        assert!(s.present);
        assert_eq!(s.storage, "file");
        assert!(s.size_bytes > 0);
        // mtime is best-effort; accept None on exotic filesystems but
        // assert that an OK Some() looks like an ISO-8601 date.
        if let Some(iso) = &s.modified_iso {
            assert!(iso.len() >= 19, "iso too short: {iso}");
            assert!(iso.contains('T') || iso.contains(' '), "iso shape: {iso}");
        }
    }

    #[test]
    fn cookies_status_does_not_leak_body() {
        // Defense in depth: serializing the status should never contain
        // the cookies.txt body, even if a future refactor accidentally
        // adds it to the struct.
        let d = temp_dir();
        let path = d.join(COOKIES_FILE_NAME);
        fs::write(&path, "SECRET_COOKIE_VALUE_DO_NOT_LEAK\n").unwrap();
        let s = cookies_status_with_keyring(&d, false);
        let raw = serde_json::to_string(&s).unwrap();
        assert!(
            !raw.contains("SECRET_COOKIE_VALUE_DO_NOT_LEAK"),
            "cookies body leaked into status: {raw}"
        );
    }

    #[test]
    fn create_cookies_template_writes_utf8_no_bom() {
        let d = temp_dir();
        write_cookies_template_to(&d).expect("template write must succeed");
        let bytes = fs::read(d.join(COOKIES_FILE_NAME)).unwrap();
        // No UTF-8 BOM (Cloudflare's parser would trip on a leading BOM).
        assert!(bytes.len() >= 3);
        assert_ne!(
            &bytes[..3],
            &[0xEF, 0xBB, 0xBF],
            "template must not start with a UTF-8 BOM"
        );
        let text = String::from_utf8(bytes).expect("template must be valid UTF-8");
        // Inline-instructions sanity: the comment headers we promise to
        // ship must actually appear in the file.
        assert!(text.contains("JavDBMagnet cookies.txt"));
        assert!(text.contains("方法 A"));
        assert!(text.contains("方法 B"));
        assert!(text.contains("_jdb_session"));
        assert!(text.contains("cf_clearance"));
        // No real-looking secret pattern (XXX placeholder is fine).
        assert!(text.contains("_jdb_session=XXX"));
    }

    #[test]
    fn validate_legacy_rd_token_passes_valid_value() {
        // Sanity: the 52-char ASCII-alphanumeric shape that
        // `secret_store::is_valid_rd_token` accepts must also clear
        // the legacy-import gate.
        assert!(super::validate_legacy_rd_token(&"A".repeat(52)).is_ok());
    }

    #[test]
    fn validate_legacy_rd_token_rejects_with_warning_text() {
        // A malformed legacy token must produce a warning string that
        // names the field and tells the user nothing was written. The
        // exact wording is checked here so future refactors can't
        // accidentally drop the "credential store ... untouched"
        // promise that callers (and the report.warnings vec) rely on.
        let err =
            super::validate_legacy_rd_token("abc-123").expect_err("dash must fail");
        assert!(err.contains("RD_API_TOKEN"), "got: {err}");
        assert!(err.contains("credential store"), "got: {err}");
        assert!(err.contains("untouched"), "got: {err}");
        // And neither the dirty value nor any hint of its bytes leaks.
        assert!(!err.contains("abc-123"), "warning echoed dirty value: {err}");
    }

    #[test]
    fn validate_legacy_rd_token_rejects_overlong_and_non_ascii() {
        assert!(super::validate_legacy_rd_token(&"a".repeat(256)).is_err());
        assert!(super::validate_legacy_rd_token("ＡＢＣ123").is_err());
        // Empty also fails — caller in import_rd_token only ever invokes
        // us with a non-empty token (parse_env filters empty), but we
        // still encode the rule.
        assert!(super::validate_legacy_rd_token("").is_err());
    }

    #[test]
    fn validate_cookies_input_rejects_empty() {
        // The paste box can't infer intent from blank text — refuse with a
        // stable code instead of silently doing nothing.
        let err = super::validate_cookies_input("").expect_err("must reject empty");
        assert_eq!(err, "cookies_empty");
        let err = super::validate_cookies_input("   \n\t  ")
            .expect_err("must reject whitespace-only");
        assert_eq!(err, "cookies_empty");
    }

    #[test]
    fn validate_cookies_input_rejects_oversized() {
        // Mirrors check_cookies_format's contract — the >64KiB cap fires
        // before any keyring or sidecar touch can happen.
        use crate::cookie_store::{COOKIES_MAX_BYTES, COOKIES_TOO_LARGE_ERR};
        let huge = "a".repeat(COOKIES_MAX_BYTES + 1);
        let err = super::validate_cookies_input(&huge)
            .expect_err("must reject oversized cookies");
        assert_eq!(err, COOKIES_TOO_LARGE_ERR);
    }

    #[test]
    fn validate_cookies_input_trims_whitespace_around_real_value() {
        // Users frequently copy a Cookie: header with trailing newline or
        // padding spaces from DevTools. The validator must strip those
        // before pushing to keyring + sidecar so two visually-identical
        // pastes don't end up as different entries.
        let v = super::validate_cookies_input(
            "\n  _jdb_session=abc; cf_clearance=xyz  \n",
        )
        .expect("realistic paste must pass");
        assert_eq!(v, "_jdb_session=abc; cf_clearance=xyz");
    }

    #[test]
    fn create_cookies_template_refuses_overwrite() {
        let d = temp_dir();
        let existing_body = "ORIGINAL_USER_COOKIES_KEEP_INTACT";
        fs::write(d.join(COOKIES_FILE_NAME), existing_body).unwrap();

        let err = write_cookies_template_to(&d).expect_err("must refuse overwrite");
        assert!(
            err.contains("已存在"),
            "error should explain cookies.txt already exists; got: {err}"
        );
        // Original content untouched.
        let after = fs::read_to_string(d.join(COOKIES_FILE_NAME)).unwrap();
        assert_eq!(after, existing_body);
    }
}

// ---------------------------------------------------------------------------
// End-to-end keyring tests (Goal 1/2/3 acceptance)
//
// These tests touch the **real** OS credential store. To avoid clobbering a
// developer machine's actual `JAVDB_COOKIES.JavDBMagnet` entry we:
//   1. Serialise all keyring-touching tests behind a single Mutex
//      (cargo runs tests on multiple threads by default).
//   2. Snapshot the user's pre-test value, clear it, run the test, then
//      restore the snapshot in `Drop` so even a panicking test leaves the
//      keyring in the user's original state.
//
// A keyring backend that's missing (e.g. CI without a session) will surface
// as `set_cookies`/`get_cookies` errors — the sandbox propagates those so
// the test is recorded as failing rather than silently passing.
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests_cookies_e2e {
    use super::*;
    use std::env;
    use std::fs;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::{Mutex, MutexGuard, OnceLock};

    /// One global mutex so concurrent keyring tests don't race over the
    /// shared `JAVDB_COOKIES.JavDBMagnet` entry.
    fn keyring_lock() -> MutexGuard<'static, ()> {
        static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
        LOCK.get_or_init(|| Mutex::new(()))
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// RAII guard that snapshots the user's pre-test cookies and restores
    /// them on drop. Holds the global keyring lock for the test's lifetime.
    struct KeyringSandbox {
        _guard: MutexGuard<'static, ()>,
        saved: Option<String>,
    }

    impl KeyringSandbox {
        fn new() -> Self {
            let guard = keyring_lock();
            let saved = crate::cookie_store::get_cookies()
                .ok()
                .flatten()
                .filter(|s| !s.is_empty());
            // Start from a known-empty state. Backend failure is benign here
            // because tests using the sandbox call `set_cookies` themselves
            // and will fail loudly if the backend's broken.
            let _ = crate::cookie_store::delete_cookies();
            Self { _guard: guard, saved }
        }
    }

    impl Drop for KeyringSandbox {
        fn drop(&mut self) {
            let _ = crate::cookie_store::delete_cookies();
            if let Some(saved) = &self.saved {
                let _ = crate::cookie_store::set_cookies(saved);
            }
        }
    }

    fn temp_dir() -> std::path::PathBuf {
        static COUNTER: AtomicUsize = AtomicUsize::new(0);
        let id = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir = env::temp_dir().join(format!(
            "javdbmagnet-cookies-e2e-{}-{}",
            std::process::id(),
            id
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    // -----------------------------------------------------------------
    // Goal 1: refresh / startup migration — file→keyring→delete
    // -----------------------------------------------------------------

    #[test]
    fn goal_1_migration_writes_keyring_and_removes_file() {
        let _sb = KeyringSandbox::new();

        let d = temp_dir();
        let path = d.join(COOKIES_FILE_NAME);
        let test_cookies =
            "_jdb_session=e2e_jdb_session; cf_clearance=e2e_cf_clearance; locale=zh";
        fs::write(&path, test_cookies).unwrap();

        let migrated = crate::migrate_cookies_from_file(&path)
            .expect("real-content file must yield a migration");
        assert_eq!(migrated, test_cookies, "migration must surface trimmed value");

        // File invariant: deleted (the entire point of the migration).
        assert!(
            !path.exists(),
            "cookies.txt must be removed after a successful migration",
        );

        // Keyring invariant: the value is now persisted in the credential
        // store. This is the half that was previously untested — without
        // this assertion we couldn't claim Goal 1 ("Cookie 會被存入 windows
        // 認證器") was actually satisfied at runtime.
        let stored = crate::cookie_store::get_cookies()
            .expect("keyring read must succeed")
            .expect("keyring must hold the migrated value");
        assert_eq!(stored, test_cookies);
    }

    #[test]
    fn goal_1_oversized_template_migrates_just_the_cookie_line() {
        // Regression for the real-user bug: a cookies.txt that's the template
        // scaffold + one real cookie line at the bottom is ~2.5 KiB total
        // (the template's Chinese instructions alone are ~1.8 KiB). Windows
        // Credential Manager rejects generic-credential blobs that large, so
        // writing the raw file content fails — silently when launched from
        // Explorer because stderr has nowhere to go. After the
        // `extract_cookie_lines` filter, only the real cookie line is
        // written, which is well within the Windows blob cap.
        let _sb = KeyringSandbox::new();
        let d = temp_dir();
        let path = d.join(COOKIES_FILE_NAME);
        let real_cookies =
            "_jdb_session=regress_session; cf_clearance=regress_cf; locale=zh";
        // Reproduce the structure the production template generator emits:
        // a wall of `#`-prefixed comment lines, then the user's pasted line.
        let mut bloat = String::new();
        for i in 0..120 {
            bloat.push_str(&format!(
                "# line {i:03} 把你的 JavDB 登入 cookie 貼到本檔最後一行\n",
            ));
        }
        bloat.push_str(real_cookies);
        bloat.push('\n');
        assert!(
            bloat.len() > 1500,
            "fixture must exceed the conservative Windows cap to exercise the bug",
        );
        fs::write(&path, &bloat).unwrap();

        let migrated = crate::migrate_cookies_from_file(&path)
            .expect("migration must succeed despite an oversized raw file");
        assert_eq!(
            migrated, real_cookies,
            "migration must store only the cookie pairs, not the comments",
        );
        assert!(
            !path.exists(),
            "file must be removed after a successful migration",
        );
        let stored = crate::cookie_store::get_cookies()
            .expect("keyring read")
            .expect("keyring must hold the migrated cookie pairs");
        assert_eq!(stored, real_cookies);
    }

    #[test]
    fn goal_1_template_only_file_leaves_keyring_untouched() {
        // Symmetric guarantee: a freshly-created template (no real cookies
        // yet) MUST NOT migrate. Otherwise users would lose their good
        // keyring entry the moment they clicked "create template" then
        // restarted.
        let _sb = KeyringSandbox::new();
        let preexisting =
            "_jdb_session=preexisting_session; cf_clearance=preexisting_cf";
        crate::cookie_store::set_cookies(preexisting)
            .expect("seed keyring with a pre-existing value");

        let d = temp_dir();
        let template_only = "# JavDBMagnet cookies.txt\n\
                             # ====\n\
                             # _jdb_session=XXX; cf_clearance=XXX; locale=zh\n\
                             # === 在下面貼上你的 cookie 整行 ===\n\n";
        fs::write(d.join(COOKIES_FILE_NAME), template_only).unwrap();

        let result = crate::migrate_cookies_from_file(&d.join(COOKIES_FILE_NAME));
        assert!(result.is_none(), "template-only file must not migrate");

        // Keyring value untouched.
        let kept = crate::cookie_store::get_cookies()
            .expect("keyring read")
            .expect("keyring value must remain");
        assert_eq!(kept, preexisting);
        // File still on disk so user can edit it.
        assert!(d.join(COOKIES_FILE_NAME).exists());
    }

    // -----------------------------------------------------------------
    // Goal 2: three storage labels reflect real state
    // -----------------------------------------------------------------

    #[test]
    fn goal_2_status_reports_none_when_neither_file_nor_keyring() {
        let _sb = KeyringSandbox::new(); // keyring is empty after sandbox setup
        let d = temp_dir(); // no file
        let s = cookies_status_for(&d);
        assert_eq!(s.storage, "none", "no file + no keyring → storage=none");
        assert!(!s.present);
        assert!(s.modified_iso.is_none());
        assert_eq!(s.size_bytes, 0);
    }

    #[test]
    fn goal_2_status_reports_keyring_when_only_keyring_has_value() {
        let _sb = KeyringSandbox::new();
        crate::cookie_store::set_cookies(
            "_jdb_session=label_test; cf_clearance=label_test_cf",
        )
        .expect("seed keyring");
        let d = temp_dir(); // no file
        let s = cookies_status_for(&d);
        assert_eq!(
            s.storage, "keyring",
            "keyring-only state must surface storage=keyring so the UI shows the right label",
        );
        assert!(s.present);
        assert!(s.modified_iso.is_none(), "keyring has no mtime");
        assert_eq!(s.size_bytes, 0, "keyring has no on-disk size");
    }

    #[test]
    fn goal_2_status_reports_file_when_file_present_regardless_of_keyring() {
        // File "wins" because it's the user's most recent intent (they
        // just pasted new cookies). The next migration runs the
        // file→keyring promotion.
        let _sb = KeyringSandbox::new();
        crate::cookie_store::set_cookies("_jdb_session=older_keyring_value")
            .expect("seed keyring");

        let d = temp_dir();
        fs::write(
            d.join(COOKIES_FILE_NAME),
            "_jdb_session=brand_new; cf_clearance=brand_new",
        )
        .unwrap();

        let s = cookies_status_for(&d);
        assert_eq!(s.storage, "file", "file presence must win even when keyring is populated");
        assert!(s.present);
        assert!(s.size_bytes > 0);
    }

    // -----------------------------------------------------------------
    // Goal 3: paste UI path — save_cookies_local
    // -----------------------------------------------------------------

    #[test]
    fn goal_3_paste_path_writes_keyring_and_removes_stale_file() {
        let _sb = KeyringSandbox::new();

        let d = temp_dir();
        // Pretend an older cookies.txt is still sitting in the data dir
        // (e.g. user edited it but is now using the paste UI instead).
        fs::write(d.join(COOKIES_FILE_NAME), "stale legacy contents").unwrap();

        let saved = save_cookies_local(
            &d,
            "  _jdb_session=paste_session; cf_clearance=paste_cf  \n",
        )
        .expect("paste with realistic value must succeed");

        assert_eq!(
            saved,
            "_jdb_session=paste_session; cf_clearance=paste_cf",
            "value must be trimmed before persisting",
        );

        // Keyring invariant
        let in_keyring = crate::cookie_store::get_cookies()
            .expect("keyring read")
            .expect("keyring must hold the pasted value");
        assert_eq!(in_keyring, saved);

        // File invariant: stale plaintext is gone so the next startup
        // can't re-migrate older content over the fresh paste.
        assert!(
            !d.join(COOKIES_FILE_NAME).exists(),
            "stale cookies.txt must be removed by the paste path",
        );

        // And after the paste, cookies_status_for must report keyring.
        let s = cookies_status_for(&d);
        assert_eq!(s.storage, "keyring");
        assert!(s.present);
    }

    #[test]
    fn goal_3_paste_path_rejects_empty_without_touching_keyring() {
        // Defense in depth: the validator runs before any keyring write,
        // so a bug that lets empty input through still can't blank a
        // real entry. We seed a value, attempt an empty paste, and
        // verify the value survives.
        let _sb = KeyringSandbox::new();
        let preexisting = "_jdb_session=keep_me_alive";
        crate::cookie_store::set_cookies(preexisting).expect("seed");

        let d = temp_dir();
        let err = save_cookies_local(&d, "   \n\t").expect_err("empty must error");
        assert_eq!(err, "cookies_empty");

        let still_there = crate::cookie_store::get_cookies()
            .expect("keyring read")
            .expect("keyring must still hold pre-paste value");
        assert_eq!(still_there, preexisting);
    }

    #[test]
    fn goal_3_paste_path_rejects_oversized_without_touching_keyring() {
        let _sb = KeyringSandbox::new();
        let preexisting = "_jdb_session=keep_me_alive";
        crate::cookie_store::set_cookies(preexisting).expect("seed");

        let d = temp_dir();
        let huge = "a".repeat(crate::cookie_store::COOKIES_MAX_BYTES + 1);
        let err = save_cookies_local(&d, &huge).expect_err("oversized must error");
        assert_eq!(err, crate::cookie_store::COOKIES_TOO_LARGE_ERR);

        let still_there = crate::cookie_store::get_cookies()
            .expect("keyring read")
            .expect("keyring must still hold pre-paste value");
        assert_eq!(still_there, preexisting);
    }

    // -----------------------------------------------------------------
    // Clear path — clear_cookies_local
    //
    // Drives the pure half of `clear_cookies`; the #[tauri::command]
    // itself needs `State<SidecarManager>`, which can't be built without
    // a live Tauri app harness. The sidecar push it adds on top is
    // covered by tests/test_sidecar_protocol.py.
    // -----------------------------------------------------------------

    #[test]
    fn clear_removes_both_the_file_and_the_keyring_entry() {
        let _sb = KeyringSandbox::new();
        crate::cookie_store::set_cookies("_jdb_session=clear_me; cf_clearance=clear_cf")
            .expect("seed keyring");

        let d = temp_dir();
        fs::write(
            d.join(COOKIES_FILE_NAME),
            "_jdb_session=clear_me; cf_clearance=clear_cf",
        )
        .unwrap();

        clear_cookies_local(&d).expect("clear must succeed");

        assert!(
            !d.join(COOKIES_FILE_NAME).exists(),
            "plaintext cookies.txt must be gone",
        );
        assert!(
            crate::cookie_store::get_cookies()
                .expect("keyring read")
                .is_none(),
            "credential-store entry must be gone",
        );

        // The user-visible half: the 設定 tab reads this, and it must stop
        // claiming cookies are configured.
        let s = cookies_status_for(&d);
        assert_eq!(s.storage, "none");
        assert!(!s.present);
    }

    #[test]
    fn clear_succeeds_when_only_the_keyring_has_a_value() {
        // Steady state after a migration is keyring-only with no file, so
        // a missing cookies.txt is the COMMON case, not an error.
        let _sb = KeyringSandbox::new();
        crate::cookie_store::set_cookies("_jdb_session=keyring_only").expect("seed");

        let d = temp_dir(); // no file
        clear_cookies_local(&d).expect("absent cookies.txt must not fail the clear");

        assert!(crate::cookie_store::get_cookies()
            .expect("keyring read")
            .is_none());
        assert_eq!(cookies_status_for(&d).storage, "none");
    }

    #[test]
    fn clear_removes_a_template_only_file_too() {
        // A bare template holds no secret, but its mere existence forces
        // cookies_status_with_keyring to report storage="file",
        // present=true — so leaving it behind would show the user "已建立"
        // immediately after they cleared.
        let _sb = KeyringSandbox::new();
        let d = temp_dir();
        let template_only = "# JavDBMagnet cookies.txt\n\
                             # ====\n\
                             # _jdb_session=XXX; cf_clearance=XXX; locale=zh\n\
                             # === 在下面貼上你的 cookie 整行 ===\n\n";
        fs::write(d.join(COOKIES_FILE_NAME), template_only).unwrap();

        clear_cookies_local(&d).expect("clear must succeed");

        assert!(!d.join(COOKIES_FILE_NAME).exists());
        assert_eq!(
            cookies_status_for(&d).storage,
            "none",
            "status must not stay stuck on \"file\" after a clear",
        );
    }

    #[test]
    fn clear_sticks_across_a_restart_no_re_migration() {
        // The load-bearing regression. `migrate_cookies_from_file` runs on
        // every handshake — and sooner, from the UI's on-mount
        // `migrate_cookies_now`. If the clear left cookies.txt on disk,
        // this call would write the cleared value straight back into the
        // credential store and the user would watch their clear undo
        // itself without touching anything.
        let _sb = KeyringSandbox::new();
        let secret = "_jdb_session=resurrect_me; cf_clearance=resurrect_cf";
        crate::cookie_store::set_cookies(secret).expect("seed keyring");

        let d = temp_dir();
        fs::write(d.join(COOKIES_FILE_NAME), secret).unwrap();

        clear_cookies_local(&d).expect("clear must succeed");

        let remigrated = crate::migrate_cookies_from_file(&d.join(COOKIES_FILE_NAME));
        assert!(
            remigrated.is_none(),
            "nothing may be left on disk for the next handshake to re-migrate",
        );
        assert!(
            crate::cookie_store::get_cookies()
                .expect("keyring read")
                .is_none(),
            "the cleared value must not reappear in the credential store",
        );
    }
}

#[cfg(test)]
mod tests_p115 {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    #[test]
    fn p115_has_cookies_returns_present_bool_shape_only() {
        let absent = p115_has_cookies_from(None);
        assert_eq!(serde_json::to_value(&absent).unwrap(), json!({ "present": false }));

        let empty = p115_has_cookies_from(Some(String::new()));
        assert_eq!(serde_json::to_value(&empty).unwrap(), json!({ "present": false }));

        let present = p115_has_cookies_from(Some(
            "UID=123456_A1_1; CID=cid1; SEID=seid1; KID=kid1".to_string(),
        ));
        let serialized = serde_json::to_value(&present).unwrap();
        assert_eq!(serialized, json!({ "present": true }));
        let text = serialized.to_string();
        assert!(!text.contains("UID="));
        assert!(!text.contains("CID="));
    }

    #[tokio::test]
    async fn p115_add_offline_rejects_empty_and_over_20_before_sidecar() {
        let dead = SidecarManager::dead_for_tests("must not be reached");

        let empty_err = p115_add_offline_with(&dead, vec![], None)
            .await
            .expect_err("empty handle_ids must fail");
        assert_eq!(empty_err, "bad_request");

        let too_many: Vec<String> = (0..=MAX_P115_BATCH_SIZE).map(|i| format!("h-{i}")).collect();
        assert_eq!(too_many.len(), 21);
        let over_err = p115_add_offline_with(&dead, too_many, None)
            .await
            .expect_err(">20 handle_ids must fail");
        assert_eq!(over_err, "bad_request");

        // Invalid wp_path_id also rejected before reaching sidecar.
        let bad_wp_err = p115_add_offline_with(&dead, vec!["h-1".to_string()], Some("abc".to_string()))
            .await
            .expect_err("non-digit wp_path_id must fail");
        assert_eq!(bad_wp_err, "bad_request");

        // Exactly 20 handle_ids passes Rust guard and reaches dead sidecar.
        let exact_20: Vec<String> = (0..MAX_P115_BATCH_SIZE).map(|i| format!("h-{i}")).collect();
        let reached_sidecar = p115_add_offline_with(&dead, exact_20, Some("12345".to_string()))
            .await
            .expect_err("dead sidecar returns dead error");
        assert_eq!(reached_sidecar, "sidecar is dead: must not be reached");
    }

    #[tokio::test]
    async fn p115_task_list_rejects_out_of_range_page_before_sidecar() {
        let dead = SidecarManager::dead_for_tests("must not be reached");

        assert_eq!(
            p115_task_list_with(&dead, Some(0)).await.unwrap_err(),
            "bad_request"
        );
        assert_eq!(
            p115_task_list_with(&dead, Some(101)).await.unwrap_err(),
            "bad_request"
        );
        // Valid boundaries (1, 100, None->1) reach sidecar.
        for valid in [None, Some(1), Some(100)] {
            assert_eq!(
                p115_task_list_with(&dead, valid).await.unwrap_err(),
                "sidecar is dead: must not be reached"
            );
        }
    }

    #[tokio::test]
    async fn p115_qr_complete_rejects_invalid_args_before_sidecar() {
        let dead = SidecarManager::dead_for_tests("must not be reached");

        assert_eq!(
            p115_qr_complete_with(&dead, "".to_string(), "tv".to_string(), |_| Ok(()))
                .await
                .unwrap_err(),
            "bad_request"
        );
        assert_eq!(
            p115_qr_complete_with(&dead, "uid-1".to_string(), "web".to_string(), |_| Ok(()))
                .await
                .unwrap_err(),
            "bad_request"
        );
        assert_eq!(
            p115_qr_complete_with(&dead, "uid-1".to_string(), "qandroid".to_string(), |_| Ok(()))
                .await
                .unwrap_err(),
            "bad_request"
        );
        // Allowed apps reach sidecar.
        for allowed in crate::settings::ALLOWED_P115_QR_APPS {
            assert_eq!(
                p115_qr_complete_with(&dead, "uid-1".to_string(), allowed.to_string(), |_| Ok(()))
                    .await
                    .unwrap_err(),
                "sidecar is dead: must not be reached",
                "allowed={allowed}"
            );
        }
    }

    #[tokio::test]
    async fn p115_qr_complete_keyring_failure_does_not_push_to_sidecar() {
        let exchange_resp = json!({
            "ok": true,
            "request_id": "r-1",
            "exchange": {
                "cookie_header": "UID=123456_A1_1; CID=cid_secret; SEID=seid_secret; KID=kid_secret",
                "uid_masked": "123***56",
                "app": "tv"
            }
        });
        let pushed = Arc::new(AtomicBool::new(false));
        let pushed_clone = Arc::clone(&pushed);

        let err = finalize_p115_qr_exchange(
            exchange_resp,
            "tv",
            |_cookies| Err("keyring set: access denied".to_string()),
            |_cookies| {
                let flag = Arc::clone(&pushed_clone);
                async move {
                    flag.store(true, Ordering::SeqCst);
                    Ok(json!({ "ok": true }))
                }
            },
        )
        .await
        .expect_err("keyring failure must abort completion");

        assert!(err.contains("keyring set: access denied"), "got: {err}");
        assert!(
            !pushed.load(Ordering::SeqCst),
            "p115_set_cookies must NOT be called when keyring write fails"
        );
    }

    #[tokio::test]
    async fn p115_qr_complete_success_writes_keyring_then_pushes_and_redacts_output() {
        let raw_cookie = "EXTRA=drop; UID=123456_A1_1; CID=cid_secret; SEID=seid_secret; KID=kid_secret";
        let expected_norm = "UID=123456_A1_1; CID=cid_secret; SEID=seid_secret; KID=kid_secret";
        let exchange_resp = json!({
            "ok": true,
            "request_id": "r-1",
            "exchange": {
                "cookie_header": raw_cookie,
                "uid_masked": "123***56",
                "app": "linux"
            }
        });

        let stored_val = Arc::new(std::sync::Mutex::new(String::new()));
        let pushed_val = Arc::new(std::sync::Mutex::new(String::new()));
        let stored_clone = Arc::clone(&stored_val);
        let pushed_clone = Arc::clone(&pushed_val);

        let result = finalize_p115_qr_exchange(
            exchange_resp,
            "linux",
            move |cookies| {
                *stored_clone.lock().unwrap() = cookies.to_string();
                Ok(())
            },
            move |cookies| {
                let p = Arc::clone(&pushed_clone);
                async move {
                    *p.lock().unwrap() = cookies;
                    Ok(json!({ "ok": true, "set": true, "uid_masked": "123***56" }))
                }
            },
        )
        .await
        .expect("qr completion must succeed");

        assert_eq!(*stored_val.lock().unwrap(), expected_norm);
        assert_eq!(*pushed_val.lock().unwrap(), expected_norm);

        let serialized = serde_json::to_string(&result).unwrap();
        assert_eq!(
            serde_json::to_value(&result).unwrap(),
            json!({
                "logged_in": true,
                "uid_masked": "123***56",
                "app": "linux"
            })
        );
        for forbidden in ["cookie_header", "cid_secret", "seid_secret", "kid_secret", "UID="] {
            assert!(
                !serialized.contains(forbidden),
                "P115LoginResult leaked {forbidden}: {serialized}"
            );
        }
    }

    #[test]
    fn ensure_ok_returns_pure_error_code_for_p115_errors() {
        for code in [
            "p115_not_logged_in",
            "p115_auth_expired",
            "p115_captcha_required",
            "p115_rate_limited",
            "p115_quota_exceeded",
        ] {
            let resp = json!({
                "ok": false,
                "request_id": "r-1",
                "error": {
                    "code": code,
                    "message": "detailed message that must not be appended",
                    "internal": "internal trace"
                }
            });
            assert_eq!(ensure_ok(&resp).unwrap_err(), code);
        }
    }

    #[test]
    fn parse_p115_responses_unwraps_nested_envelopes() {
        let start = parse_p115_qr_start(json!({
            "ok": true,
            "qr": { "uid": "u1", "time": 1700000000, "sign": "s1", "qrcode": "https://115.com/scan/dg-1" }
        }))
        .unwrap();
        assert_eq!(start.uid, "u1");
        assert_eq!(start.time, 1700000000);

        let poll = parse_p115_qr_poll(json!({
            "ok": true,
            "poll": { "status": "expired", "raw_status": null }
        }))
        .unwrap();
        assert_eq!(poll.status, "expired");
        assert_eq!(poll.raw_status, None);

        let session = parse_p115_check_session(json!({
            "ok": true,
            "session": { "valid": true, "uid_masked": "12***78", "has_sign": true }
        }))
        .unwrap();
        assert!(session.valid && session.has_sign);

        let reg = parse_p115_register_ed2k(json!({
            "ok": true,
            "registered": [{
                "handle_id": "h-1",
                "name": "Movie.mp4",
                "size_bytes": 1024,
                "ed2k_redacted": "ed2k://|file|Movie.mp4|1024|deadbeef...|/",
                "deduped": false
            }],
            "invalid": ["bad"]
        }))
        .unwrap();
        assert_eq!(reg.registered.len(), 1);
        assert_eq!(reg.invalid, vec!["bad"]);

        let forgot = parse_p115_forget_ed2k(&json!({ "ok": true, "forgot": 3 })).unwrap();
        assert_eq!(forgot, 3);

        let batch = parse_p115_add_offline(json!({
            "ok": true,
            "batch": {
                "results": [{
                    "handle_id": "h-1",
                    "status": "added",
                    "info_hash": "abc",
                    "errcode": 0,
                    "message": ""
                }],
                "unknown_handles": ["h-9"],
                "circuit_break": "p115_captcha_required"
            }
        }))
        .unwrap();
        assert_eq!(batch.results.len(), 1);
        assert_eq!(batch.unknown_handles, vec!["h-9"]);
        assert_eq!(batch.circuit_break.as_deref(), Some("p115_captcha_required"));

        let tasks = parse_p115_task_list(json!({
            "ok": true,
            "task_list": {
                "page": 1,
                "page_count": 2,
                "count": 1,
                "tasks": [{
                    "info_hash": "abc",
                    "name": "Movie.mp4",
                    "size_bytes": 1024,
                    "status": "completed",
                    "raw_status": 2,
                    "percent_done": 100.0,
                    "file_id": "f1"
                }]
            }
        }))
        .unwrap();
        assert_eq!(tasks.page, 1);
        assert_eq!(tasks.tasks.len(), 1);
    }

    #[test]
    fn extract_p115_cookie_paste_accepts_valid_prefix_and_strips_noise() {
        let simple = "UID=123456_A1_1; CID=cid1; SEID=seid1; KID=kid1";
        assert_eq!(
            extract_and_validate_p115_cookie_paste(simple).unwrap(),
            simple
        );

        // Browser DevTools copy with "Cookie:" prefix and >2048B of unrelated noise cookies.
        let noise = "x".repeat(3000);
        let pasted = format!(
            "Cookie: _ga={noise}; KID=kid9; UID=987654_B2_2; foo=bar; CID=cid9; SEID=seid9; tz=8"
        );
        assert!(pasted.len() > 2048);
        assert_eq!(
            extract_and_validate_p115_cookie_paste(&pasted).unwrap(),
            "UID=987654_B2_2; CID=cid9; SEID=seid9; KID=kid9"
        );

        // Lowercase prefix also works.
        let lower = "cookie: UID=111; CID=c; SEID=s; KID=k";
        assert_eq!(
            extract_and_validate_p115_cookie_paste(lower).unwrap(),
            "UID=111; CID=c; SEID=s; KID=k"
        );
    }

    #[test]
    fn extract_p115_cookie_paste_rejects_missing_keys_crlf_and_oversized() {
        let over_16k = format!(
            "UID=123; CID=c; SEID=s; KID=k; NOISE={}",
            "n".repeat(P115_COOKIE_PASTE_MAX_BYTES)
        );
        let over_2k_extracted = format!(
            "UID=123; CID=c; SEID=s; KID={}",
            "k".repeat(crate::p115_store::P115_COOKIES_MAX_BYTES)
        );
        for bad in [
            "",
            "   ",
            "中文不崩潰",
            "Cookie: UID=123; CID=c; SEID=s", // missing KID
            "UID=abc_1; CID=c; SEID=s; KID=k", // non-digit UID prefix
            "UID=123; CID=c; SEID=s; KID=k\r\nX-Injected: 1",
            "UID=123; CID=c\n; SEID=s; KID=k",
            "UID=123; CID=c\r; SEID=s; KID=k",
            "UID=123; CID=c\0; SEID=s; KID=k",
            over_16k.as_str(),
            over_2k_extracted.as_str(),
        ] {
            let err = extract_and_validate_p115_cookie_paste(bad)
                .expect_err(&format!("must reject: {bad:?}"));
            assert_eq!(err, crate::p115_store::P115_COOKIES_FORMAT_ERR);
        }
    }

    #[tokio::test]
    async fn p115_save_cookies_keyring_failure_does_not_push_to_sidecar() {
        let pushed = Arc::new(AtomicBool::new(false));
        let pushed_clone = Arc::clone(&pushed);

        let err = p115_save_cookies_with(
            "Cookie: UID=123456_A1_1; CID=c1; SEID=s1; KID=k1".to_string(),
            |_norm| Err("keyring set: denied".to_string()),
            |_norm| {
                let flag = Arc::clone(&pushed_clone);
                async move {
                    flag.store(true, Ordering::SeqCst);
                    Ok(json!({ "ok": true }))
                }
            },
        )
        .await
        .expect_err("keyring failure must abort save");

        assert!(err.contains("keyring set: denied"), "got: {err}");
        assert!(
            !pushed.load(Ordering::SeqCst),
            "p115_set_cookies must NOT be called when keyring write fails"
        );
    }

    #[tokio::test]
    async fn p115_save_cookies_success_writes_keyring_then_pushes_normalized() {
        let expected = "UID=123456_A1_1; CID=c1; SEID=s1; KID=k1";
        let stored = Arc::new(std::sync::Mutex::new(String::new()));
        let pushed = Arc::new(std::sync::Mutex::new(String::new()));
        let stored_clone = Arc::clone(&stored);
        let pushed_clone = Arc::clone(&pushed);

        p115_save_cookies_with(
            "Cookie: EXTRA=1; KID=k1; UID=123456_A1_1; CID=c1; SEID=s1".to_string(),
            move |norm| {
                *stored_clone.lock().unwrap() = norm.to_string();
                Ok(())
            },
            move |norm| {
                let p = Arc::clone(&pushed_clone);
                async move {
                    *p.lock().unwrap() = norm;
                    Ok(json!({ "ok": true, "set": true }))
                }
            },
        )
        .await
        .expect("save must succeed");

        assert_eq!(*stored.lock().unwrap(), expected);
        assert_eq!(*pushed.lock().unwrap(), expected);
    }

    #[test]
    fn resolve_existing_download_dir_validates_and_falls_back() {
        let missing = resolve_existing_download_dir(None, "");
        assert!(missing.unwrap_err().starts_with("no_download_dir"));

        let missing_empty_arg = resolve_existing_download_dir(Some("   ".to_string()), "");
        assert!(missing_empty_arg.unwrap_err().starts_with("no_download_dir"));

        let base = std::env::temp_dir().join(format!("javdb_dl_cmd_test_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();

        let not_exist = base.join("does_not_exist");
        let err = resolve_existing_download_dir(None, &not_exist.to_string_lossy()).unwrap_err();
        assert!(err.starts_with("dir_not_writable"));

        let ok_cfg = resolve_existing_download_dir(None, &base.to_string_lossy()).unwrap();
        assert_eq!(ok_cfg, base);

        let ok_arg = resolve_existing_download_dir(
            Some(base.to_string_lossy().to_string()),
            &not_exist.to_string_lossy(),
        )
        .unwrap();
        assert_eq!(ok_arg, base);

        let _ = std::fs::remove_dir_all(&base);
    }

    #[tokio::test]
    async fn rd_send_magnet_ingest_failure_is_best_effort_and_returns_outcome() {
        let base = std::env::temp_dir().join(format!(
            "javdb_rd_send_best_effort_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();

        let parsed = ParsedRdSend::Completed(RdSendOutcome::Completed {
            torrent_id: "T_OK".to_string(),
            name: "Movie".to_string(),
            links: vec![RdLink {
                original: "https://real-debrid.com/d/ORIG".to_string(),
                download: "https://s12.download.real-debrid.com/d/SECRET/movie.mp4".to_string(),
                filename: "movie.mp4".to_string(),
                filesize: 1024,
                streamable: 1,
                error: None,
            }],
        });

        let outcome = apply_rd_send_side_effects(parsed, &base, "SNOS-192", |_tid, _code, _links| async {
            Err("disk write failed https://s12.download.real-debrid.com/d/SECRET/movie.mp4".to_string())
        })
        .await
        .expect("ingest failure must not fail rd_send_magnet");

        match outcome {
            RdSendOutcome::Completed {
                torrent_id, links, ..
            } => {
                assert_eq!(torrent_id, "T_OK");
                assert_eq!(links.len(), 1);
            }
            _ => panic!("expected Completed outcome"),
        }

        let _ = std::fs::remove_dir_all(&base);
    }

    #[tokio::test]
    async fn rd_check_pending_ingests_with_code_before_removing_and_is_best_effort() {
        let base = std::env::temp_dir().join(format!(
            "javdb_rd_check_best_effort_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();

        pending::add(
            &base,
            PendingEntry::new(
                "T_PEND".to_string(),
                "ABC-123".to_string(),
                "Movie".to_string(),
                "1.0GB".to_string(),
                "smart".to_string(),
            ),
        )
        .unwrap();

        let outcome = RdCheckOutcome::Completed {
            torrent_id: "T_PEND".to_string(),
            name: "Movie".to_string(),
            links: vec![RdLink {
                original: "https://real-debrid.com/d/ORIG2".to_string(),
                download: "https://s12.download.real-debrid.com/d/SEC2/movie.mp4".to_string(),
                filename: "movie.mp4".to_string(),
                filesize: 2048,
                streamable: 1,
                error: None,
            }],
        };

        let captured = std::sync::Arc::new(std::sync::Mutex::new((String::new(), false)));
        let captured_clone = std::sync::Arc::clone(&captured);
        let base_for_closure = base.clone();

        apply_rd_check_side_effects(&outcome, &base, |tid, code, _links| {
            let cap = std::sync::Arc::clone(&captured_clone);
            let dir = base_for_closure.clone();
            async move {
                let still_in_pending = pending::load(&dir)
                    .unwrap()
                    .iter()
                    .any(|e| e.torrent_id == tid);
                *cap.lock().unwrap() = (code, still_in_pending);
                Err("download_queue_size_limit_exceeded".to_string())
            }
        })
        .await
        .expect("best-effort ingest failure must not fail rd_check_pending");

        let (seen_code, was_present_during_ingest) = captured.lock().unwrap().clone();
        assert_eq!(seen_code, "ABC-123");
        assert!(
            was_present_during_ingest,
            "pending entry must still exist when ingest runs"
        );
        assert!(
            pending::load(&base).unwrap().is_empty(),
            "pending entry must be removed after ingest attempt"
        );

        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn sehuatang_cookies_status_from_maps_some_and_none() {
        assert_eq!(
            sehuatang_cookies_status_from(None),
            SehuatangCookiesStatus {
                present: false,
                storage: "none".to_string(),
            }
        );
        assert_eq!(
            sehuatang_cookies_status_from(Some(String::new())),
            SehuatangCookiesStatus {
                present: false,
                storage: "none".to_string(),
            }
        );
        assert_eq!(
            sehuatang_cookies_status_from(Some("cPNj_2132_auth=abc".to_string())),
            SehuatangCookiesStatus {
                present: true,
                storage: "keyring".to_string(),
            }
        );
    }

    #[tokio::test]
    async fn save_sehuatang_cookies_with_validates_writes_keyring_before_sidecar_push() {
        let store_called = Arc::new(AtomicBool::new(false));
        let push_called = Arc::new(AtomicBool::new(false));
        let sc = Arc::clone(&store_called);
        let pc = Arc::clone(&push_called);

        let invalid_err = save_sehuatang_cookies_with(
            "invalid_cookie_without_equals".to_string(),
            move |_| {
                sc.store(true, Ordering::SeqCst);
                Ok(())
            },
            move |_| {
                let p = Arc::clone(&pc);
                async move {
                    p.store(true, Ordering::SeqCst);
                    Ok(json!({ "ok": true }))
                }
            },
        )
        .await
        .expect_err("validation failure must abort save");
        assert_eq!(
            invalid_err,
            crate::sehuatang_cookie_store::SEHUATANG_COOKIES_INVALID_ERR
        );
        assert!(
            !store_called.load(Ordering::SeqCst),
            "keyring must NOT be touched when validation fails"
        );
        assert!(
            !push_called.load(Ordering::SeqCst),
            "sidecar must NOT be called when validation fails"
        );

        let push_after_keyring_err = Arc::new(AtomicBool::new(false));
        let pak = Arc::clone(&push_after_keyring_err);
        let keyring_err = save_sehuatang_cookies_with(
            "Cookie: cPNj_2132_auth=abc; _safe=xyz".to_string(),
            |_| Err("keyring set: denied".to_string()),
            move |_| {
                let p = Arc::clone(&pak);
                async move {
                    p.store(true, Ordering::SeqCst);
                    Ok(json!({ "ok": true }))
                }
            },
        )
        .await
        .expect_err("keyring failure must abort save");
        assert!(keyring_err.contains("keyring set: denied"), "got: {keyring_err}");
        assert!(
            !push_after_keyring_err.load(Ordering::SeqCst),
            "sidecar must NOT be called when keyring write fails"
        );

        let stored = Arc::new(std::sync::Mutex::new(String::new()));
        let pushed = Arc::new(std::sync::Mutex::new(String::new()));
        let stored_clone = Arc::clone(&stored);
        let pushed_clone = Arc::clone(&pushed);
        let status = save_sehuatang_cookies_with(
            "  Cookie: cPNj_2132_auth=abc; _safe=xyz  ".to_string(),
            move |norm| {
                *stored_clone.lock().unwrap() = norm.to_string();
                Ok(())
            },
            move |norm| {
                let p = Arc::clone(&pushed_clone);
                async move {
                    *p.lock().unwrap() = norm;
                    Ok(json!({ "ok": true, "set": true }))
                }
            },
        )
        .await
        .expect("valid save must succeed");
        assert_eq!(
            status,
            SehuatangCookiesStatus {
                present: true,
                storage: "keyring".to_string(),
            }
        );
        assert_eq!(*stored.lock().unwrap(), "cPNj_2132_auth=abc; _safe=xyz");
        assert_eq!(*pushed.lock().unwrap(), "cPNj_2132_auth=abc; _safe=xyz");
    }

    #[tokio::test]
    async fn clear_sehuatang_cookies_with_reports_stale_when_sidecar_fails() {
        let deleted = Arc::new(AtomicBool::new(false));
        let dc = Arc::clone(&deleted);
        let err = clear_sehuatang_cookies_with(
            move || {
                dc.store(true, Ordering::SeqCst);
                Ok(())
            },
            || async { Err("sidecar dead".to_string()) },
        )
        .await
        .expect_err("sidecar failure must surface stale prefix");
        assert!(deleted.load(Ordering::SeqCst), "keyring delete must run first");
        assert!(
            err.starts_with("sehuatang_cookies_cleared_sidecar_stale:"),
            "unexpected err: {err}"
        );

        let err_not_ok = clear_sehuatang_cookies_with(
            || Ok(()),
            || async {
                Ok(json!({
                    "ok": false,
                    "error": { "code": "bad_request", "message": "not ready" }
                }))
            },
        )
        .await
        .expect_err("sidecar error envelope must surface stale prefix");
        assert!(
            err_not_ok.starts_with("sehuatang_cookies_cleared_sidecar_stale:"),
            "unexpected err: {err_not_ok}"
        );

        let status = clear_sehuatang_cookies_with(
            || Ok(()),
            || async { Ok(json!({ "ok": true, "set": false })) },
        )
        .await
        .expect("clean clear must succeed");
        assert_eq!(
            status,
            SehuatangCookiesStatus {
                present: false,
                storage: "none".to_string(),
            }
        );
    }

    #[test]
    fn parse_fetch_sehuatang_response_unwraps_result_and_errors() {
        let ok_resp = json!({
            "ok": true,
            "request_id": "r-1",
            "result": {
                "engine": "curl_cffi",
                "url": "https://www.sehuatang.org/thread-1-1-1.html",
                "code": "FC2-PPV-1234567",
                "title": "Sample",
                "magnet_count": 1,
                "magnets": []
            }
        });
        let unwrapped = parse_fetch_sehuatang_response(ok_resp).expect("ok must unwrap");
        assert_eq!(unwrapped["code"], "FC2-PPV-1234567");
        assert_eq!(unwrapped["magnet_count"], 1);

        let err_resp = json!({
            "ok": false,
            "error": {
                "code": "cloudflare_block",
                "message": "Sehuatang returned 403 / verification gate"
            }
        });
        let err = parse_fetch_sehuatang_response(err_resp).expect_err("err must propagate");
        assert_eq!(err, "Sehuatang returned 403 / verification gate");

        let bare_err = json!({ "ok": false });
        assert_eq!(
            parse_fetch_sehuatang_response(bare_err).unwrap_err(),
            "unknown error"
        );
    }
}
