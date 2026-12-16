//! Settings storage backed by tauri-plugin-store.
//!
//! Schema follows design spec §4.1. Field defaults match the legacy GUI's
//! .env defaults so the M7 importer can map values 1:1.

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, State};
use tauri_plugin_store::StoreExt;

use crate::path_manager::PathManager;
use crate::sidecar_manager::{MAX_RD_CACHE_WAIT_SECS, MIN_RD_CACHE_WAIT_SECS};
use crate::STORE_FILE;

const SETTINGS_KEY: &str = "settings";

/// Allowed 115 QR login terminal slots (user-approved whitelist).
/// Must stay in sync with Python sidecar and TypeScript frontend.
pub const ALLOWED_P115_QR_APPS: [&str; 4] = ["tv", "linux", "mac", "windows"];
pub const DEFAULT_P115_QR_APP: &str = "tv";
pub const MAX_P115_WP_PATH_ID_LEN: usize = 32;

pub const DEFAULT_DOWNLOAD_CONCURRENCY: u32 = 2;
pub const MIN_DOWNLOAD_CONCURRENCY: u32 = 1;
pub const MAX_DOWNLOAD_CONCURRENCY: u32 = 5;

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct UiSettings {
    pub theme: String,
    pub scale: String,
}

impl Default for UiSettings {
    fn default() -> Self {
        Self {
            theme: "light".to_string(),
            scale: "auto".to_string(),
        }
    }
}

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct RdSettings {
    pub api_token: String,
    pub file_pick: String,
    pub min_size_mb: u32,
    pub cache_wait_seconds: u32,
}

impl Default for RdSettings {
    fn default() -> Self {
        Self {
            api_token: String::new(),
            file_pick: "smart".to_string(),
            min_size_mb: 500,
            cache_wait_seconds: 15,
        }
    }
}

fn default_p115_qr_app() -> String {
    DEFAULT_P115_QR_APP.to_string()
}

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
pub struct P115Settings {
    #[serde(default = "default_p115_qr_app")]
    pub qr_app: String,
    #[serde(default)]
    pub wp_path_id: String,
}

impl Default for P115Settings {
    fn default() -> Self {
        Self {
            qr_app: default_p115_qr_app(),
            wp_path_id: String::new(),
        }
    }
}

fn default_download_concurrency() -> u32 {
    DEFAULT_DOWNLOAD_CONCURRENCY
}

#[derive(Debug, Serialize, Deserialize, Clone, PartialEq, Eq)]
pub struct DownloadSettings {
    /// 下載目標根目錄（絕對路徑）。空字串代表尚未設定。
    #[serde(default)]
    pub download_dir: String,
    /// 最大同時下載數，預設 2，有效範圍 1..=5。
    #[serde(default = "default_download_concurrency")]
    pub max_concurrency: u32,
}

impl Default for DownloadSettings {
    fn default() -> Self {
        Self {
            download_dir: String::new(),
            max_concurrency: DEFAULT_DOWNLOAD_CONCURRENCY,
        }
    }
}

fn default_version() -> u32 {
    1
}

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct Settings {
    #[serde(default = "default_version")]
    pub version: u32,
    #[serde(default)]
    pub ui: UiSettings,
    #[serde(default)]
    pub rd: RdSettings,
    #[serde(default)]
    pub p115: P115Settings,
    #[serde(default)]
    pub download: DownloadSettings,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            version: 1,
            ui: UiSettings::default(),
            rd: RdSettings::default(),
            p115: P115Settings::default(),
            download: DownloadSettings::default(),
        }
    }
}

/// Normalize persisted 115 settings: unknown `qr_app` falls back to `"tv"`,
/// and invalid/overlong `wp_path_id` is cleared to `""`.
pub(crate) fn normalize_p115_settings(mut p115: P115Settings) -> P115Settings {
    if !ALLOWED_P115_QR_APPS.contains(&p115.qr_app.as_str()) {
        p115.qr_app = DEFAULT_P115_QR_APP.to_string();
    }
    let trimmed = p115.wp_path_id.trim();
    if trimmed.is_empty()
        || trimmed.len() > MAX_P115_WP_PATH_ID_LEN
        || !trimmed.bytes().all(|b| b.is_ascii_digit())
    {
        p115.wp_path_id.clear();
    } else if trimmed.len() != p115.wp_path_id.len() {
        p115.wp_path_id = trimmed.to_string();
    }
    p115
}

/// Normalize persisted download settings: trim `download_dir` and clamp
/// `max_concurrency` to `MIN_DOWNLOAD_CONCURRENCY..=MAX_DOWNLOAD_CONCURRENCY`.
pub(crate) fn normalize_download_settings(mut download: DownloadSettings) -> DownloadSettings {
    download.download_dir = download.download_dir.trim().to_string();
    download.max_concurrency = download
        .max_concurrency
        .clamp(MIN_DOWNLOAD_CONCURRENCY, MAX_DOWNLOAD_CONCURRENCY);
    download
}

/// Clamp persisted RD numerics and normalize 115 / download settings into the
/// ranges accepted by the backend and sidecar.
/// The frontend validates too, but legacy import and hand-edited
/// settings.json bypass it — and an out-of-range value silently breaks
/// every RD send at `timeout_for` with an unrelated-looking error.
pub(crate) fn clamp_rd_settings(mut s: Settings) -> Settings {
    s.rd.cache_wait_seconds = s.rd.cache_wait_seconds.clamp(
        MIN_RD_CACHE_WAIT_SECS as u32,
        MAX_RD_CACHE_WAIT_SECS as u32,
    );
    s.rd.min_size_mb = s.rd.min_size_mb.min(1_000_000);
    s.p115 = normalize_p115_settings(s.p115);
    s.download = normalize_download_settings(s.download);
    s
}

fn without_secrets(mut settings: Settings) -> Settings {
    // M5 moved RD token storage to the OS credential store. Keep the legacy
    // field in the schema for migration compatibility, but never return it
    // to the WebView and never persist a new plaintext value through this
    // command surface.
    settings.rd.api_token.clear();
    settings
}

#[derive(Debug, Serialize)]
pub struct PathInfo {
    pub data_dir: String,
    pub log_dir: String,
}

#[tauri::command]
pub fn get_paths(path_manager: State<PathManager>) -> PathInfo {
    PathInfo {
        data_dir: path_manager.data_dir.display().to_string(),
        log_dir: path_manager.log_dir.display().to_string(),
    }
}

#[tauri::command]
pub fn read_settings(
    app: AppHandle,
    path_manager: State<PathManager>,
) -> Result<Settings, String> {
    // Use an absolute path so tauri-plugin-store does NOT resolve under
    // BaseDirectory::AppData (which would land in %APPDATA%\<identifier>\,
    // not the spec's %APPDATA%\JavDBMagnet\).
    let store_path = path_manager.data_dir.join(STORE_FILE);
    let store = app.store(store_path).map_err(|e| e.to_string())?;
    match store.get(SETTINGS_KEY) {
        Some(v) => serde_json::from_value::<Settings>(v)
            // Clamping on the way OUT, not only on the way in. write_settings
            // was the sole clamp site, which left every value that reached
            // settings.json by another route unbounded: the legacy importer
            // writes the store directly, and the file is plain JSON a user can
            // edit. An out-of-range cache_wait_seconds makes sidecar_manager's
            // timeout_for reject EVERY rd_send_magnet before it is even sent,
            // with an error that says nothing about settings — and the editor
            // cannot rescue it, because settingsValid blocks saving until the
            // user fixes the value by hand.
            .map(clamp_rd_settings)
            .map(without_secrets)
            .map_err(|e| e.to_string()),
        None => Ok(without_secrets(Settings::default())),
    }
}

#[tauri::command]
pub fn write_settings(
    app: AppHandle,
    path_manager: State<PathManager>,
    settings: Settings,
) -> Result<(), String> {
    let store_path = path_manager.data_dir.join(STORE_FILE);
    let store = app.store(store_path).map_err(|e| e.to_string())?;
    let value = serde_json::to_value(without_secrets(clamp_rd_settings(settings)))
        .map_err(|e| e.to_string())?;
    store.set(SETTINGS_KEY, value);
    store.save().map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn without_secrets_clears_legacy_rd_token_field() {
        let mut settings = Settings::default();
        settings.rd.api_token = "SECRET_TOKEN_SHOULD_NOT_CROSS_WEBVIEW".to_string();

        let sanitized = without_secrets(settings);

        assert_eq!(sanitized.rd.api_token, "");
    }

    #[test]
    fn clamp_rd_settings_clamps_out_of_bounds_values() {
        let mut s = Settings::default();
        s.rd.cache_wait_seconds = 1;
        s.rd.min_size_mb = 5_000_000;
        let clamped = clamp_rd_settings(s);
        assert_eq!(clamped.rd.cache_wait_seconds, 5);
        assert_eq!(clamped.rd.min_size_mb, 1_000_000);

        let mut s2 = Settings::default();
        s2.rd.cache_wait_seconds = 9999;
        let clamped2 = clamp_rd_settings(s2);
        assert_eq!(clamped2.rd.cache_wait_seconds, 300);

        let mut s3 = Settings::default();
        s3.rd.cache_wait_seconds = 15;
        s3.rd.min_size_mb = 500;
        let clamped3 = clamp_rd_settings(s3);
        assert_eq!(clamped3.rd.cache_wait_seconds, 15);
        assert_eq!(clamped3.rd.min_size_mb, 500);
    }

    #[test]
    fn legacy_settings_json_without_p115_deserializes_with_defaults() {
        let legacy = serde_json::json!({
            "version": 1,
            "ui": { "theme": "dark", "scale": "1.0" },
            "rd": {
                "api_token": "",
                "file_pick": "smart",
                "min_size_mb": 500,
                "cache_wait_seconds": 15
            }
        });
        let parsed: Settings = serde_json::from_value(legacy).expect("legacy settings deserialize");
        assert_eq!(parsed.p115.qr_app, "tv");
        assert_eq!(parsed.p115.wp_path_id, "");
    }

    #[test]
    fn p115_settings_normalize_enforces_whitelist_and_wp_path_id_rules() {
        // Every allowed qr_app is preserved.
        for allowed in ALLOWED_P115_QR_APPS {
            let mut s = Settings::default();
            s.p115.qr_app = allowed.to_string();
            s.p115.wp_path_id = "123456".to_string();
            let norm = clamp_rd_settings(s);
            assert_eq!(norm.p115.qr_app, allowed);
            assert_eq!(norm.p115.wp_path_id, "123456");
        }

        // Disallowed qr_app falls back to "tv".
        for bad_app in ["web", "qandroid", "alipaymini", "wechatmini", "TV", ""] {
            let mut s = Settings::default();
            s.p115.qr_app = bad_app.to_string();
            let norm = clamp_rd_settings(s);
            assert_eq!(norm.p115.qr_app, "tv", "bad_app={bad_app:?}");
        }

        // wp_path_id boundary: 32 digits ok, 33 digits / non-digits cleared.
        let mut exact32 = Settings::default();
        exact32.p115.wp_path_id = "9".repeat(MAX_P115_WP_PATH_ID_LEN);
        assert_eq!(
            clamp_rd_settings(exact32).p115.wp_path_id,
            "9".repeat(MAX_P115_WP_PATH_ID_LEN)
        );

        for bad_wp in [
            "9".repeat(MAX_P115_WP_PATH_ID_LEN + 1),
            "123abc".to_string(),
            "-1".to_string(),
            "12.34".to_string(),
            "   ".to_string(),
        ] {
            let mut s = Settings::default();
            s.p115.wp_path_id = bad_wp.clone();
            assert_eq!(
                clamp_rd_settings(s).p115.wp_path_id,
                "",
                "bad_wp={bad_wp:?}"
            );
        }
    }

    #[test]
    fn legacy_settings_json_without_download_deserializes_with_defaults() {
        let legacy = serde_json::json!({
            "version": 1,
            "ui": { "theme": "dark", "scale": "1.0" },
            "rd": {
                "api_token": "",
                "file_pick": "smart",
                "min_size_mb": 500,
                "cache_wait_seconds": 15
            },
            "p115": {
                "qr_app": "tv",
                "wp_path_id": ""
            }
        });
        let parsed: Settings = serde_json::from_value(legacy).expect("legacy settings deserialize");
        assert_eq!(parsed.download.download_dir, "");
        assert_eq!(parsed.download.max_concurrency, DEFAULT_DOWNLOAD_CONCURRENCY);
    }

    #[test]
    fn download_settings_normalize_clamps_concurrency_and_trims_dir() {
        let mut s_low = Settings::default();
        s_low.download.max_concurrency = 0;
        s_low.download.download_dir = "  D:\\Downloads  ".to_string();
        let norm_low = clamp_rd_settings(s_low);
        assert_eq!(norm_low.download.max_concurrency, MIN_DOWNLOAD_CONCURRENCY);
        assert_eq!(norm_low.download.download_dir, "D:\\Downloads");

        let mut s_high = Settings::default();
        s_high.download.max_concurrency = 99;
        let norm_high = clamp_rd_settings(s_high);
        assert_eq!(norm_high.download.max_concurrency, MAX_DOWNLOAD_CONCURRENCY);

        for valid in MIN_DOWNLOAD_CONCURRENCY..=MAX_DOWNLOAD_CONCURRENCY {
            let mut s = Settings::default();
            s.download.max_concurrency = valid;
            assert_eq!(clamp_rd_settings(s).download.max_concurrency, valid);
        }
    }
}
