//! Debug-only HTTP-to-Tauri-IPC bridge for automated E2E tests.
//!
//! Spawns a real Tauri `Wry` `AppHandle` on the main thread (with windows
//! cleared so no GUI window opens), manages real `PathManager` and
//! `SidecarManager`, and serves `POST /invoke` + `/__e2e/*` over HTTP/1.1 on
//! `127.0.0.1:0`.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::{Arc, Condvar, Mutex};

use serde::{de::DeserializeOwned, Serialize};
use serde_json::{json, Map, Value};
use tauri::{AppHandle, Manager, Wry};

use crate::download_manager::DownloadManager;
use crate::download_store::DownloadEnqueueInput;
use crate::path_manager::PathManager;
use crate::pending::PendingStore;
use crate::sidecar_manager::SidecarManager;
use crate::{
    commands, cookie_store, load_handshake_inputs, p115_store, secret_store,
    sehuatang_cookie_store, settings,
    TauriEventSink,
};

const MAX_HTTP_HEADER_BYTES: usize = 64 * 1024;
const MAX_HTTP_BODY_BYTES: usize = 16 * 1024 * 1024;

#[derive(Debug, Default)]
struct E2EClipboard {
    latest: String,
    history: Vec<String>,
}

impl E2EClipboard {
    fn write_text(&mut self, text: String) {
        self.latest = text.clone();
        self.history.push(text);
    }

    fn clear(&mut self) {
        self.latest.clear();
        self.history.clear();
    }

    fn snapshot(&self) -> Value {
        json!({
            "text": self.latest,
            "history": self.history,
        })
    }
}

#[derive(Debug, Clone, Serialize)]
struct OpenedRecord {
    kind: String,
    target: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    with: Option<String>,
}

#[derive(Debug, Default)]
struct E2EOpenedLog {
    entries: Vec<OpenedRecord>,
}

impl E2EOpenedLog {
    fn record(&mut self, kind: &str, target: String, with: Option<String>) {
        self.entries.push(OpenedRecord {
            kind: kind.to_string(),
            target,
            with,
        });
    }

    fn clear(&mut self) {
        self.entries.clear();
    }

    fn snapshot(&self) -> Value {
        json!({ "opened": self.entries })
    }
}

#[derive(Default)]
struct BridgeState {
    clipboard: Mutex<E2EClipboard>,
    opened: Mutex<E2EOpenedLog>,
    shutdown_flag: Mutex<bool>,
    shutdown_cv: Condvar,
}

impl BridgeState {
    fn signal_shutdown(&self) {
        let mut flag = self.shutdown_flag.lock().unwrap_or_else(|e| e.into_inner());
        *flag = true;
        self.shutdown_cv.notify_all();
    }

    fn wait_for_shutdown(&self) {
        let mut flag = self.shutdown_flag.lock().unwrap_or_else(|e| e.into_inner());
        while !*flag {
            flag = self
                .shutdown_cv
                .wait(flag)
                .unwrap_or_else(|e| e.into_inner());
        }
    }
}

/// Convert a Tauri v2 camelCase argument key to Rust snake_case.
/// Keys already in snake_case (or lowercase single words) are preserved.
pub fn camel_to_snake(key: &str) -> String {
    if key.contains('_') || !key.bytes().any(|b| b.is_ascii_uppercase()) {
        return key.to_string();
    }
    let mut out = String::with_capacity(key.len() + 4);
    for (idx, ch) in key.chars().enumerate() {
        if ch.is_ascii_uppercase() {
            if idx > 0 {
                out.push('_');
            }
            out.push(ch.to_ascii_lowercase());
        } else {
            out.push(ch);
        }
    }
    out
}

/// Normalize top-level Tauri IPC argument keys from camelCase to snake_case
/// while leaving nested struct fields (e.g. `settings`, `options`) untouched.
pub fn normalize_ipc_args(args: Value) -> Result<Map<String, Value>, String> {
    let raw_map = match args {
        Value::Null => return Ok(Map::new()),
        Value::Object(map) => map,
        other => {
            return Err(format!(
                "invoke args must be a JSON object or null, got {other}"
            ))
        }
    };

    let mut normalized = Map::with_capacity(raw_map.len());
    // Insert snake_case entries first so explicit snake_case keys take precedence
    // over camelCase aliases if both are somehow supplied.
    let mut camel_entries = Vec::new();
    for (k, v) in raw_map {
        let snake = camel_to_snake(&k);
        if snake == k {
            normalized.insert(k, v);
        } else {
            camel_entries.push((snake, v));
        }
    }
    for (snake, v) in camel_entries {
        normalized.entry(snake).or_insert(v);
    }
    Ok(normalized)
}

fn req_str(args: &Map<String, Value>, key: &str) -> Result<String, String> {
    match args.get(key) {
        Some(Value::String(s)) => Ok(s.clone()),
        Some(other) => Err(format!("argument '{key}' must be a string, got {other}")),
        None => Err(format!("missing required argument '{key}'")),
    }
}

fn req_json<T: DeserializeOwned>(args: &Map<String, Value>, key: &str) -> Result<T, String> {
    let val = args
        .get(key)
        .ok_or_else(|| format!("missing required argument '{key}'"))?;
    serde_json::from_value(val.clone())
        .map_err(|e| format!("invalid argument '{key}': {e}"))
}

fn opt_json<T: DeserializeOwned>(
    args: &Map<String, Value>,
    key: &str,
) -> Result<Option<T>, String> {
    match args.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(val) => serde_json::from_value(val.clone())
            .map(Some)
            .map_err(|e| format!("invalid argument '{key}': {e}")),
    }
}

fn to_json_value<T: Serialize>(res: Result<T, String>) -> Result<Value, String> {
    res.and_then(|v| serde_json::to_value(v).map_err(|e| e.to_string()))
}

fn validate_cleanup_service_name(service: &str) -> Result<(), String> {
    if !service.starts_with(secret_store::E2E_SERVICE_PREFIX)
        || service.len() <= secret_store::E2E_SERVICE_PREFIX.len()
    {
        return Err(format!(
            "refusing keyring cleanup outside E2E sandbox (active service={service:?}; set JAVDB_E2E_KEYRING_SERVICE=JavDBMagnet-E2E-<id>)"
        ));
    }
    Ok(())
}

/// Delete all E2E keyring credentials under `JAVDB_E2E_KEYRING_SERVICE`.
/// Refuses to run unless the active keyring service strictly starts with
/// `JavDBMagnet-E2E-` so real user credentials can never be deleted.
pub fn cleanup_e2e_keyring() -> Result<(), String> {
    let svc = secret_store::keyring_service();
    validate_cleanup_service_name(svc.as_ref())?;
    p115_store::delete_p115_cookies()?;
    sehuatang_cookie_store::delete_sehuatang_cookies()?;
    secret_store::delete_rd_token()?;
    cookie_store::delete_cookies()?;
    Ok(())
}

async fn dispatch_invoke(
    app: &AppHandle<Wry>,
    bridge: &BridgeState,
    cmd: &str,
    raw_args: Value,
) -> Result<Value, String> {
    let args = normalize_ipc_args(raw_args)?;
    match cmd {
        "get_paths" => {
            let res = settings::get_paths(app.state::<PathManager>());
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "read_settings" => {
            to_json_value(settings::read_settings(app.clone(), app.state::<PathManager>()))
        }
        "write_settings" => {
            let s: settings::Settings = req_json(&args, "settings")?;
            to_json_value(settings::write_settings(
                app.clone(),
                app.state::<PathManager>(),
                s,
            ))
        }
        "sidecar_ping" => {
            to_json_value(commands::sidecar_ping(app.state::<SidecarManager>()).await)
        }
        "fetch_javdb" => {
            let url = req_str(&args, "url")?;
            let batch_id = req_str(&args, "batch_id")?;
            to_json_value(
                commands::fetch_javdb(app.state::<SidecarManager>(), url, batch_id).await,
            )
        }
        "fetch_sehuatang" => {
            let url = req_str(&args, "url")?;
            let batch_id = req_str(&args, "batch_id")?;
            to_json_value(
                commands::fetch_sehuatang(app.state::<SidecarManager>(), url, batch_id).await,
            )
        }
        "copy_magnet" => {
            let handle_id = req_str(&args, "handle_id")?;
            let sidecar = app.state::<SidecarManager>();
            let resp = sidecar
                .request("resolve_magnet", json!({ "handle_id": handle_id }))
                .await?;
            let magnet = commands::extract_resolved_magnet(resp)?;
            bridge
                .clipboard
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .write_text(magnet);
            Ok(Value::Null)
        }
        "copy_magnets_bulk" => {
            let handle_ids: Vec<String> = req_json(&args, "handle_ids")?;
            let sidecar = app.state::<SidecarManager>();
            let resp = sidecar
                .request("resolve_magnets", json!({ "handle_ids": handle_ids }))
                .await?;
            let (lines, unknown) = commands::resolved_magnets_from_response(&resp)?;
            let copied = lines.len();
            if !lines.is_empty() {
                bridge
                    .clipboard
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .write_text(lines.join("\n"));
            }
            serde_json::to_value(commands::CopyBulkResult { copied, unknown })
                .map_err(|e| e.to_string())
        }
        "copy_rd_links_bulk" => {
            let links: Vec<String> = req_json(&args, "links")?;
            let res = match commands::prepare_rd_links_clipboard(&links) {
                Some((joined, copied)) => {
                    bridge
                        .clipboard
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .write_text(joined);
                    commands::CopyRdLinksBulkResult { copied }
                }
                None => commands::CopyRdLinksBulkResult { copied: 0 },
            };
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "forget_magnets" => {
            let handle_ids: Option<Vec<String>> = opt_json(&args, "handle_ids")?;
            to_json_value(
                commands::forget_magnets(app.state::<SidecarManager>(), handle_ids).await,
            )
        }
        "register_magnets" => {
            let magnets: Vec<String> = req_json(&args, "magnets")?;
            to_json_value(
                commands::register_magnets(app.state::<SidecarManager>(), magnets).await,
            )
        }
        "rd_has_token" => to_json_value(commands::rd_has_token().await),
        "rd_test_token" => {
            let token = req_str(&args, "token")?;
            to_json_value(commands::rd_test_token(app.state::<SidecarManager>(), token).await)
        }
        "rd_save_token" => {
            let token = req_str(&args, "token")?;
            to_json_value(commands::rd_save_token(app.state::<SidecarManager>(), token).await)
        }
        "rd_clear_token" => {
            to_json_value(commands::rd_clear_token(app.state::<SidecarManager>()).await)
        }
        "rd_check_user" => {
            to_json_value(commands::rd_check_user(app.state::<SidecarManager>()).await)
        }
        "rd_send_magnet" => {
            let handle_id = req_str(&args, "handle_id")?;
            let options: Option<commands::RdSendOptions> = opt_json(&args, "options")?;
            to_json_value(
                commands::rd_send_magnet(
                    app.state::<SidecarManager>(),
                    app.state::<PendingStore>(),
                    app.state::<Arc<DownloadManager>>(),
                    handle_id,
                    options,
                )
                .await,
            )
        }
        "rd_check_pending" => {
            let torrent_id = req_str(&args, "torrent_id")?;
            let strategy: Option<String> = opt_json(&args, "strategy")?;
            to_json_value(
                commands::rd_check_pending(
                    app.state::<SidecarManager>(),
                    app.state::<PendingStore>(),
                    app.state::<Arc<DownloadManager>>(),
                    torrent_id,
                    strategy,
                )
                .await,
            )
        }
        "pending_list" => {
            to_json_value(commands::pending_list(app.state::<PendingStore>()).await)
        }
        "pending_remove" => {
            let torrent_id = req_str(&args, "torrent_id")?;
            to_json_value(
                commands::pending_remove(app.state::<PendingStore>(), torrent_id).await,
            )
        }
        "pending_clear" => {
            to_json_value(commands::pending_clear(app.state::<PendingStore>()).await)
        }
        "download_list" => {
            to_json_value(commands::download_list(app.state::<Arc<DownloadManager>>()).await)
        }
        "download_enqueue" => {
            let items: Vec<DownloadEnqueueInput> = req_json(&args, "items")?;
            to_json_value(
                commands::download_enqueue(app.state::<Arc<DownloadManager>>(), items).await,
            )
        }
        "download_start" => {
            let task_id = req_str(&args, "task_id")?;
            to_json_value(
                commands::download_start(
                    app.clone(),
                    app.state::<PathManager>(),
                    app.state::<Arc<DownloadManager>>(),
                    task_id,
                )
                .await,
            )
        }
        "download_start_all" => to_json_value(
            commands::download_start_all(
                app.clone(),
                app.state::<PathManager>(),
                app.state::<Arc<DownloadManager>>(),
            )
            .await,
        ),
        "download_pause" => {
            let task_id = req_str(&args, "task_id")?;
            to_json_value(
                commands::download_pause(app.state::<Arc<DownloadManager>>(), task_id).await,
            )
        }
        "download_pause_all" => to_json_value(
            commands::download_pause_all(app.state::<Arc<DownloadManager>>()).await,
        ),
        "download_cancel" => {
            let task_id = req_str(&args, "task_id")?;
            let delete_part: Option<bool> = opt_json(&args, "delete_part")?;
            to_json_value(
                commands::download_cancel(
                    app.state::<Arc<DownloadManager>>(),
                    task_id,
                    delete_part,
                )
                .await,
            )
        }
        "download_retry" => {
            let task_id = req_str(&args, "task_id")?;
            to_json_value(
                commands::download_retry(
                    app.clone(),
                    app.state::<PathManager>(),
                    app.state::<Arc<DownloadManager>>(),
                    task_id,
                )
                .await,
            )
        }
        "download_retry_failed" => to_json_value(
            commands::download_retry_failed(
                app.clone(),
                app.state::<PathManager>(),
                app.state::<Arc<DownloadManager>>(),
            )
            .await,
        ),
        "download_remove" => {
            let task_id = req_str(&args, "task_id")?;
            let delete_part: Option<bool> = opt_json(&args, "delete_part")?;
            to_json_value(
                commands::download_remove(
                    app.state::<Arc<DownloadManager>>(),
                    task_id,
                    delete_part,
                )
                .await,
            )
        }
        "download_clear_completed" => to_json_value(
            commands::download_clear_completed(app.state::<Arc<DownloadManager>>()).await,
        ),
        "download_pick_dir" => Ok(json!(null)),
        "download_open_dir" => {
            let path: Option<String> = opt_json(&args, "path")?;
            let configured = if path.as_deref().map(str::trim).unwrap_or("").is_empty() {
                settings::read_settings(app.clone(), app.state::<PathManager>())?
                    .download
                    .download_dir
            } else {
                String::new()
            };
            let dir = commands::resolve_existing_download_dir(path, &configured)?;
            bridge
                .opened
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .record("download_dir", dir.display().to_string(), None);
            Ok(Value::Null)
        }
        "download_set_concurrency" => {
            let max_concurrency: u32 = req_json(&args, "max_concurrency")?;
            to_json_value(
                commands::download_set_concurrency(
                    app.clone(),
                    app.state::<PathManager>(),
                    app.state::<Arc<DownloadManager>>(),
                    max_concurrency,
                )
                .await,
            )
        }
        "get_legacy_default_dir" => Ok(json!(commands::get_legacy_default_dir())),
        "preview_legacy_import" => {
            let source_dir = req_str(&args, "source_dir")?;
            to_json_value(commands::preview_legacy_import(source_dir))
        }
        "apply_legacy_import" => {
            let source_dir = req_str(&args, "source_dir")?;
            to_json_value(
                commands::apply_legacy_import(
                    app.clone(),
                    app.state::<PathManager>(),
                    app.state::<PendingStore>(),
                    app.state::<SidecarManager>(),
                    source_dir,
                )
                .await,
            )
        }
        "get_cookies_status" => {
            let res = commands::get_cookies_status(app.state::<PathManager>());
            serde_json::to_value(res).map_err(|e| e.to_string())
        }
        "migrate_cookies_now" => {
            to_json_value(
                commands::migrate_cookies_now(
                    app.state::<SidecarManager>(),
                    app.state::<PathManager>(),
                )
                .await,
            )
        }
        "save_cookies" => {
            let cookies = req_str(&args, "cookies")?;
            to_json_value(
                commands::save_cookies(
                    app.state::<SidecarManager>(),
                    app.state::<PathManager>(),
                    cookies,
                )
                .await,
            )
        }
        "clear_cookies" => {
            to_json_value(
                commands::clear_cookies(
                    app.state::<SidecarManager>(),
                    app.state::<PathManager>(),
                )
                .await,
            )
        }
        "create_cookies_template" => {
            to_json_value(commands::create_cookies_template(app.state::<PathManager>()))
        }
        "open_data_dir" => {
            let pm = app.state::<PathManager>();
            bridge
                .opened
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .record("data_dir", pm.data_dir.display().to_string(), None);
            Ok(Value::Null)
        }
        "open_logs_dir" => {
            let pm = app.state::<PathManager>();
            bridge
                .opened
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .record("logs_dir", pm.log_dir.display().to_string(), None);
            Ok(Value::Null)
        }
        "update_sidecar_settings" => {
            let s = req_json(&args, "settings")?;
            to_json_value(
                commands::update_sidecar_settings(app.state::<SidecarManager>(), s).await,
            )
        }
        "p115_has_cookies" => to_json_value(commands::p115_has_cookies().await),
        "p115_save_cookies" => {
            let cookies = req_str(&args, "cookies")?;
            to_json_value(
                commands::p115_save_cookies(app.state::<SidecarManager>(), cookies).await,
            )
        }
        "p115_clear_cookies" => {
            to_json_value(commands::p115_clear_cookies(app.state::<SidecarManager>()).await)
        }
        "p115_qr_start" => {
            to_json_value(commands::p115_qr_start(app.state::<SidecarManager>()).await)
        }
        "p115_qr_poll" => {
            let uid = req_str(&args, "uid")?;
            let time: i64 = req_json(&args, "time")?;
            let sign = req_str(&args, "sign")?;
            to_json_value(
                commands::p115_qr_poll(app.state::<SidecarManager>(), uid, time, sign).await,
            )
        }
        "p115_qr_complete" => {
            let uid = req_str(&args, "uid")?;
            let qr_app = req_str(&args, "app")?;
            to_json_value(
                commands::p115_qr_complete(app.state::<SidecarManager>(), uid, qr_app).await,
            )
        }
        "p115_check_session" => {
            to_json_value(commands::p115_check_session(app.state::<SidecarManager>()).await)
        }
        "p115_register_ed2k" => {
            let links: Vec<String> = req_json(&args, "links")?;
            to_json_value(
                commands::p115_register_ed2k(app.state::<SidecarManager>(), links).await,
            )
        }
        "p115_forget_ed2k" => {
            let handle_ids: Option<Vec<String>> = opt_json(&args, "handle_ids")?;
            to_json_value(
                commands::p115_forget_ed2k(app.state::<SidecarManager>(), handle_ids).await,
            )
        }
        "p115_add_offline" => {
            let handle_ids: Vec<String> = req_json(&args, "handle_ids")?;
            let wp_path_id: Option<String> = opt_json(&args, "wp_path_id")?;
            to_json_value(
                commands::p115_add_offline(
                    app.state::<SidecarManager>(),
                    handle_ids,
                    wp_path_id,
                )
                .await,
            )
        }
        "p115_task_list" => {
            let page: Option<u32> = opt_json(&args, "page")?;
            to_json_value(commands::p115_task_list(app.state::<SidecarManager>(), page).await)
        }
        "get_sehuatang_cookies_status" => {
            to_json_value(commands::get_sehuatang_cookies_status().await)
        }
        "save_sehuatang_cookies" => {
            let cookies = req_str(&args, "cookies")?;
            to_json_value(
                commands::save_sehuatang_cookies(app.state::<SidecarManager>(), cookies).await,
            )
        }
        "clear_sehuatang_cookies" => {
            to_json_value(commands::clear_sehuatang_cookies(app.state::<SidecarManager>()).await)
        }
        "plugin:shell|open" => {
            let target = req_str(&args, "path")?;
            let with: Option<String> = opt_json(&args, "with")?;
            bridge
                .opened
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .record("shell_open", target, with);
            Ok(Value::Null)
        }
        other => Err(format!("unknown e2e command: {other}")),
    }
}

struct HttpRequest {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body: Vec<u8>,
}

fn read_http_request<R: BufRead>(reader: &mut R) -> Result<Option<HttpRequest>, String> {
    let mut request_line = String::new();
    let n = reader
        .read_line(&mut request_line)
        .map_err(|e| format!("read request line: {e}"))?;
    if n == 0 {
        return Ok(None);
    }
    let trimmed_line = request_line.trim_end_matches(['\r', '\n']);
    if trimmed_line.is_empty() {
        return Ok(None);
    }
    let mut parts = trimmed_line.split_whitespace();
    let method = parts
        .next()
        .ok_or_else(|| "missing HTTP method".to_string())?
        .to_ascii_uppercase();
    let raw_target = parts
        .next()
        .ok_or_else(|| "missing HTTP path".to_string())?;
    let path = raw_target
        .split('?')
        .next()
        .unwrap_or(raw_target)
        .to_string();

    let mut headers = HashMap::new();
    let mut total_header_bytes = request_line.len();
    loop {
        let mut line = String::new();
        let read = reader
            .read_line(&mut line)
            .map_err(|e| format!("read header line: {e}"))?;
        if read == 0 {
            break;
        }
        total_header_bytes += read;
        if total_header_bytes > MAX_HTTP_HEADER_BYTES {
            return Err("HTTP headers too large".to_string());
        }
        let clean = line.trim_end_matches(['\r', '\n']);
        if clean.is_empty() {
            break;
        }
        if let Some((k, v)) = clean.split_once(':') {
            headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_string());
        }
    }

    let content_len = match headers.get("content-length") {
        Some(raw) => {
            let len: usize = raw
                .parse()
                .map_err(|_| format!("invalid Content-Length: {raw}"))?;
            if len > MAX_HTTP_BODY_BYTES {
                return Err("HTTP body too large".to_string());
            }
            len
        }
        None => 0,
    };

    let mut body = vec![0u8; content_len];
    if content_len > 0 {
        reader
            .read_exact(&mut body)
            .map_err(|e| format!("read HTTP body: {e}"))?;
    }

    Ok(Some(HttpRequest {
        method,
        path,
        headers,
        body,
    }))
}

fn write_http_response(
    stream: &mut TcpStream,
    status: u16,
    reason: &str,
    content_type: Option<&str>,
    body: &[u8],
    close_conn: bool,
) -> std::io::Result<()> {
    let conn_val = if close_conn { "close" } else { "keep-alive" };
    let mut head = format!(
        "HTTP/1.1 {status} {reason}\r\n\
         Access-Control-Allow-Origin: *\r\n\
         Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n\
         Access-Control-Allow-Headers: Content-Type\r\n\
         Content-Length: {}\r\n\
         Connection: {conn_val}\r\n",
        body.len()
    );
    if let Some(ct) = content_type {
        head.push_str(&format!("Content-Type: {ct}\r\n"));
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes())?;
    if !body.is_empty() {
        stream.write_all(body)?;
    }
    stream.flush()
}

fn write_json_response(
    stream: &mut TcpStream,
    status: u16,
    reason: &str,
    payload: &Value,
    close_conn: bool,
) -> std::io::Result<()> {
    let body = serde_json::to_vec(payload).unwrap_or_else(|_| b"{}".to_vec());
    write_http_response(
        stream,
        status,
        reason,
        Some("application/json; charset=utf-8"),
        &body,
        close_conn,
    )
}

fn handle_connection(
    mut stream: TcpStream,
    app: AppHandle<Wry>,
    bridge: Arc<BridgeState>,
) {
    let Ok(read_stream) = stream.try_clone() else {
        return;
    };
    let mut reader = BufReader::new(read_stream);

    loop {
        let req = match read_http_request(&mut reader) {
            Ok(Some(r)) => r,
            Ok(None) => return,
            Err(e) => {
                let _ = write_json_response(
                    &mut stream,
                    400,
                    "Bad Request",
                    &json!({ "ok": false, "error": e }),
                    true,
                );
                return;
            }
        };

        let close_conn = req
            .headers
            .get("connection")
            .is_some_and(|v| v.eq_ignore_ascii_case("close"));

        if req.method == "OPTIONS" {
            if write_http_response(&mut stream, 204, "No Content", None, b"", close_conn).is_err() {
                return;
            }
            if close_conn {
                return;
            }
            continue;
        }

        let mut shutdown_after = false;
        let (status, reason, payload) = match (req.method.as_str(), req.path.as_str()) {
            ("POST", "/invoke") => match serde_json::from_slice::<Value>(&req.body) {
                Ok(body_val) => {
                    let cmd = body_val
                        .get("cmd")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    let raw_args = body_val.get("args").cloned().unwrap_or(Value::Null);
                    if cmd.is_empty() {
                        (
                            400,
                            "Bad Request",
                            json!({ "ok": false, "error": "missing cmd" }),
                        )
                    } else {
                        let res = tauri::async_runtime::block_on(dispatch_invoke(
                            &app, &bridge, &cmd, raw_args,
                        ));
                        match res {
                            Ok(data) => (200, "OK", json!({ "ok": true, "data": data })),
                            Err(err) => (200, "OK", json!({ "ok": false, "error": err })),
                        }
                    }
                }
                Err(e) => (
                    400,
                    "Bad Request",
                    json!({ "ok": false, "error": format!("invalid JSON: {e}") }),
                ),
            },
            ("GET", "/__e2e/clipboard") => {
                let snap = bridge
                    .clipboard
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .snapshot();
                (200, "OK", snap)
            }
            ("POST", "/__e2e/clipboard/clear") => {
                bridge
                    .clipboard
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .clear();
                (200, "OK", json!({ "ok": true }))
            }
            ("GET", "/__e2e/opened") => {
                let snap = bridge
                    .opened
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .snapshot();
                (200, "OK", snap)
            }
            ("POST", "/__e2e/opened/clear") => {
                bridge
                    .opened
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .clear();
                (200, "OK", json!({ "ok": true }))
            }
            ("POST", "/__e2e/cleanup_keyring") => match cleanup_e2e_keyring() {
                Ok(()) => (200, "OK", json!({ "ok": true })),
                Err(e) => (500, "Internal Server Error", json!({ "ok": false, "error": e })),
            },
            ("POST", "/__e2e/shutdown") => {
                let sidecar = app.state::<SidecarManager>();
                let _ = tauri::async_runtime::block_on(sidecar.request("shutdown", Value::Null));
                shutdown_after = true;
                (200, "OK", json!({ "ok": true }))
            }
            _ => (
                404,
                "Not Found",
                json!({ "ok": false, "error": format!("not found: {} {}", req.method, req.path) }),
            ),
        };

        if write_json_response(
            &mut stream,
            status,
            reason,
            &payload,
            close_conn || shutdown_after,
        )
        .is_err()
        {
            if shutdown_after {
                bridge.signal_shutdown();
            }
            return;
        }
        if shutdown_after {
            bridge.signal_shutdown();
            return;
        }
        if close_conn {
            return;
        }
    }
}

/// Entrypoint for `examples/e2e_bridge.rs`.
/// Supports `--cleanup-keyring` for standalone keyring cleanup, otherwise
/// initializes a headless Tauri `AppHandle<Wry>` + `SidecarManager` on the
/// main thread and serves the E2E HTTP IPC bridge until `/__e2e/shutdown`.
pub fn run_cli() -> i32 {
    if std::env::args().any(|a| a == "--cleanup-keyring") {
        match cleanup_e2e_keyring() {
            Ok(()) => return 0,
            Err(e) => {
                eprintln!("[e2e_bridge] cleanup_keyring failed: {e}");
                return 1;
            }
        }
    }

    let mut context = tauri::generate_context!();
    context.config_mut().app.windows.clear();

    let app = match tauri::Builder::default()
        .plugin(tauri_plugin_store::Builder::new().build())
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .plugin(tauri_plugin_dialog::init())
        .build(context)
    {
        Ok(a) => a,
        Err(e) => {
            eprintln!("[e2e_bridge] tauri build failed: {e}");
            return 1;
        }
    };

    let path_manager = match PathManager::new(app.handle()) {
        Ok(pm) => pm,
        Err(e) => {
            eprintln!("[e2e_bridge] PathManager::new failed: {e}");
            return 1;
        }
    };
    if let Err(e) = path_manager.ensure_dirs() {
        eprintln!("[e2e_bridge] PathManager::ensure_dirs failed: {e}");
        return 1;
    }

    let inputs = load_handshake_inputs(&path_manager);
    let paths = json!({
        "data_dir": path_manager.data_dir.to_string_lossy(),
        "log_dir": path_manager.log_dir.to_string_lossy(),
    });

    let data_dir = path_manager.data_dir.clone();
    let app_handle = app.handle().clone();
    let pending_store = PendingStore::new(path_manager.data_dir.clone());
    app.manage(path_manager);
    app.manage(pending_store);

    let initial_concurrency =
        settings::read_settings(app_handle.clone(), app.state::<PathManager>())
            .map(|s| s.download.max_concurrency)
            .unwrap_or(settings::DEFAULT_DOWNLOAD_CONCURRENCY);

    let download_manager = match DownloadManager::new(
        &data_dir,
        initial_concurrency,
        Arc::new(TauriEventSink(app_handle.clone())),
    ) {
        Ok(dm) => dm,
        Err(e) => {
            eprintln!("[e2e_bridge] DownloadManager::new failed: {e}");
            return 1;
        }
    };
    tauri::async_runtime::block_on(async {
        download_manager.spawn_progress_ticker();
    });
    app.manage(download_manager);

    let manager = match tauri::async_runtime::block_on(SidecarManager::spawn_and_handshake(
        &app_handle,
        inputs.cookies,
        inputs.rd_token,
        inputs.p115_cookies,
        inputs.sehuatang_cookies,
        inputs.settings,
        paths,
    )) {
        Ok(m) => m,
        Err(e) => {
            eprintln!("[e2e_bridge] SidecarManager::spawn_and_handshake failed: {e}");
            return 1;
        }
    };
    app.manage(manager);

    let listener = match TcpListener::bind("127.0.0.1:0") {
        Ok(l) => l,
        Err(e) => {
            eprintln!("[e2e_bridge] bind failed: {e}");
            return 1;
        }
    };
    let port = match listener.local_addr() {
        Ok(addr) => addr.port(),
        Err(e) => {
            eprintln!("[e2e_bridge] local_addr failed: {e}");
            return 1;
        }
    };

    let bridge = Arc::new(BridgeState::default());
    let app_handle = app.handle().clone();
    let server_bridge = Arc::clone(&bridge);

    std::thread::spawn(move || {
        for incoming in listener.incoming() {
            match incoming {
                Ok(stream) => {
                    let h = app_handle.clone();
                    let b = Arc::clone(&server_bridge);
                    std::thread::spawn(move || handle_connection(stream, h, b));
                }
                Err(_) => break,
            }
        }
    });

    println!(r#"E2E_BRIDGE_READY {{"port":{port}}}"#);
    let _ = std::io::stdout().flush();

    bridge.wait_for_shutdown();
    if let Some(dm) = app.try_state::<Arc<DownloadManager>>() {
        tauri::async_runtime::block_on(dm.shutdown_all());
    }
    drop(app);
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn camel_to_snake_maps_all_tauri_v2_ipc_keys() {
        assert_eq!(camel_to_snake("handleId"), "handle_id");
        assert_eq!(camel_to_snake("handleIds"), "handle_ids");
        assert_eq!(camel_to_snake("wpPathId"), "wp_path_id");
        assert_eq!(camel_to_snake("batchId"), "batch_id");
        assert_eq!(camel_to_snake("torrentId"), "torrent_id");
        assert_eq!(camel_to_snake("sourceDir"), "source_dir");
        assert_eq!(camel_to_snake("taskId"), "task_id");
        assert_eq!(camel_to_snake("deletePart"), "delete_part");
        assert_eq!(camel_to_snake("maxConcurrency"), "max_concurrency");
        // snake_case & single words preserved
        assert_eq!(camel_to_snake("handle_id"), "handle_id");
        assert_eq!(camel_to_snake("url"), "url");
        assert_eq!(camel_to_snake("with"), "with");
    }

    #[test]
    fn normalize_ipc_args_handles_camel_snake_null_and_nested_objects() {
        let map = normalize_ipc_args(json!({
            "handleId": "h-1",
            "handleIds": ["h-1", "h-2"],
            "wpPathId": "9988",
            "batchId": "b-1",
            "torrentId": "t-1",
            "sourceDir": "C:\\legacy",
            "options": {
                "file_pick": "smart",
                "min_size_mb": 500,
                "size_label": "5.0GB"
            }
        }))
        .expect("object args");

        assert_eq!(map.get("handle_id"), Some(&json!("h-1")));
        assert_eq!(map.get("handle_ids"), Some(&json!(["h-1", "h-2"])));
        assert_eq!(map.get("wp_path_id"), Some(&json!("9988")));
        assert_eq!(map.get("batch_id"), Some(&json!("b-1")));
        assert_eq!(map.get("torrent_id"), Some(&json!("t-1")));
        assert_eq!(map.get("source_dir"), Some(&json!("C:\\legacy")));
        // Nested struct fields stay snake_case untouched.
        assert_eq!(map["options"]["file_pick"], json!("smart"));
        assert_eq!(map["options"]["min_size_mb"], json!(500));

        // Null args -> empty map
        assert!(normalize_ipc_args(Value::Null).unwrap().is_empty());

        // Non-object -> error
        assert!(normalize_ipc_args(json!(["bad"])).is_err());

        // Explicit snake_case takes precedence if both present
        let both = normalize_ipc_args(json!({
            "handleId": "camel",
            "handle_id": "snake"
        }))
        .unwrap();
        assert_eq!(both.get("handle_id"), Some(&json!("snake")));
    }

    #[test]
    fn opt_json_treats_missing_and_null_as_none() {
        let args = normalize_ipc_args(json!({
            "handleIds": null,
            "wpPathId": "123"
        }))
        .unwrap();
        let ids: Option<Vec<String>> = opt_json(&args, "handle_ids").unwrap();
        assert_eq!(ids, None);
        let wp: Option<String> = opt_json(&args, "wp_path_id").unwrap();
        assert_eq!(wp, Some("123".to_string()));
        let page: Option<u32> = opt_json(&args, "page").unwrap();
        assert_eq!(page, None);
    }

    #[test]
    fn validate_cleanup_service_name_blocks_production_service() {
        assert!(validate_cleanup_service_name("JavDBMagnet").is_err());
        assert!(validate_cleanup_service_name("JavDBMagnet-E2E-").is_err());
        assert!(validate_cleanup_service_name("JavDBMagnet-E2E-worker0").is_ok());
    }

    #[test]
    fn clipboard_and_opened_buffers_isolate_and_clear() {
        let mut cb = E2EClipboard::default();
        cb.write_text("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567".into());
        cb.write_text("https://download.real-debrid.com/e2e/1.mp4".into());
        let snap = cb.snapshot();
        assert_eq!(snap["text"], json!("https://download.real-debrid.com/e2e/1.mp4"));
        assert_eq!(snap["history"].as_array().unwrap().len(), 2);
        cb.clear();
        assert_eq!(cb.snapshot()["text"], json!(""));
        assert!(cb.snapshot()["history"].as_array().unwrap().is_empty());

        let mut opened = E2EOpenedLog::default();
        opened.record("data_dir", "C:\\temp\\data".into(), None);
        opened.record("shell_open", "https://115.com/".into(), Some("chrome".into()));
        let osnap = opened.snapshot();
        assert_eq!(osnap["opened"].as_array().unwrap().len(), 2);
        assert_eq!(osnap["opened"][1]["kind"], json!("shell_open"));
        assert_eq!(osnap["opened"][1]["with"], json!("chrome"));
    }
}
