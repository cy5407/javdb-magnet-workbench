use std::net::Ipv4Addr;
use std::path::Path;
use std::time::Duration;

use reqwest::redirect::Policy;
use url::{Host, Url};

const RENAME_BACKOFF_MS: [u64; 5] = [50, 150, 400, 1000, 2000];
const MAX_FILENAME_UTF8_BYTES: usize = 200;
const MAX_PART_PATH_UTF16_UNITS: usize = 240;
const MAX_EXT_CHARS_WITH_DOT: usize = 16;

pub fn allow_loopback_from_env() -> bool {
    #[cfg(debug_assertions)]
    {
        std::env::var("JAVDB_DOWNLOAD_ALLOW_LOOPBACK").as_deref() == Ok("1")
    }
    #[cfg(not(debug_assertions))]
    {
        false
    }
}

pub fn validate_download_url(raw: &str, allow_loopback: bool) -> Result<Url, &'static str> {
    if raw.bytes().any(|b| b <= 0x1F || b == 0x7F) {
        return Err("invalid_url");
    }

    let parsed = Url::parse(raw).map_err(|_| "invalid_url")?;

    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("invalid_url");
    }

    if allow_loopback
        && parsed.scheme() == "http"
        && matches!(parsed.host(), Some(Host::Ipv4(ip)) if ip == Ipv4Addr::LOCALHOST)
    {
        return Ok(parsed);
    }

    if parsed.scheme() != "https" {
        return Err("host_not_allowed");
    }

    if parsed.port().is_some() {
        return Err("host_not_allowed");
    }

    let domain = match parsed.host() {
        Some(Host::Domain(d)) => d,
        _ => return Err("host_not_allowed"),
    };

    if domain.ends_with('.') || domain.starts_with('.') {
        return Err("host_not_allowed");
    }

    let lower = domain.to_ascii_lowercase();
    let allowed = lower == "download.real-debrid.com"
        || lower.ends_with(".download.real-debrid.com")
        || lower.ends_with(".rdeb.io");

    if allowed {
        Ok(parsed)
    } else {
        Err("host_not_allowed")
    }
}

pub fn build_redirect_policy(allow_loopback: bool) -> Policy {
    Policy::custom(move |attempt| {
        if attempt.previous().len() > 3 {
            return attempt.error("redirect_not_allowed: too many redirects");
        }
        match validate_download_url(attempt.url().as_str(), allow_loopback) {
            Ok(_) => attempt.follow(),
            Err(_) => attempt.error("redirect_not_allowed"),
        }
    })
}

pub fn build_download_client(allow_loopback: bool) -> Result<reqwest::Client, String> {
    let mut builder = reqwest::Client::builder()
        .redirect(build_redirect_policy(allow_loopback))
        .referer(false)
        .connect_timeout(Duration::from_secs(15))
        .read_timeout(Duration::from_secs(60));

    if allow_loopback {
        builder = builder.no_proxy();
    }

    builder
        .build()
        .map_err(|e| format!("build download client failed: {e}"))
}

pub fn redact_download_url(raw: &str) -> String {
    let Ok(parsed) = Url::parse(raw) else {
        return "[invalid-url]".to_string();
    };
    let scheme = parsed.scheme();
    let host = parsed.host_str().unwrap_or("unknown");
    let path = parsed.path();
    if let Some(rest) = path.strip_prefix("/d/") {
        let seg = rest.split('/').next().unwrap_or("");
        let prefix: String = seg.chars().take(8).collect();
        format!("{scheme}://{host}/d/{prefix}…")
    } else {
        format!("{scheme}://{host}/…")
    }
}

fn is_windows_reserved_name(name: &str) -> bool {
    let trimmed = name.trim_end_matches(['.', ' ']);
    let upper = trimmed.to_ascii_uppercase();
    matches!(
        upper.as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "COM¹"
            | "COM²"
            | "COM³"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
            | "LPT¹"
            | "LPT²"
            | "LPT³"
    )
}

fn prefix_if_reserved(stem: &mut String) {
    let first_part = stem.split('.').next().unwrap_or("").trim_end_matches(['.', ' ']);
    if is_windows_reserved_name(first_part) {
        stem.insert(0, '_');
    }
}

fn fallback_filename(fallback_id: &str) -> String {
    let fb: String = fallback_id
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_')
        .take(12)
        .collect();
    let fb = if fb.is_empty() {
        "file".to_string()
    } else {
        fb
    };
    format!("download_{fb}.bin")
}

fn fits_path_limits(candidate: &str, target_dir: &Path) -> bool {
    if candidate.len() > MAX_FILENAME_UTF8_BYTES {
        return false;
    }
    let part_path = target_dir.join(format!("{candidate}.part"));
    let utf16_len = part_path.to_string_lossy().encode_utf16().count();
    utf16_len <= MAX_PART_PATH_UTF16_UNITS
}

pub fn sanitize_windows_filename(raw: &str, fallback_id: &str, target_dir: &Path) -> String {
    let fallback = fallback_filename(fallback_id);

    let last_seg = raw
        .split(['/', '\\'])
        .filter(|s| !s.is_empty())
        .next_back()
        .unwrap_or("");

    if last_seg.is_empty() || last_seg == "." || last_seg == ".." {
        return fallback;
    }

    let cleaned: String = last_seg
        .chars()
        .map(|c| match c {
            '<' | '>' | ':' | '"' | '/' | '\\' | '|' | '?' | '*' => '_',
            '\x00'..='\x1F' | '\x7F' => '_',
            _ => c,
        })
        .collect();

    let trimmed = cleaned.trim_end_matches(['.', ' ']);
    if trimmed.is_empty() || trimmed == "." || trimmed == ".." {
        return fallback;
    }

    let (mut stem, ext) = match trimmed.rsplit_once('.') {
        Some((s, e)) if !e.is_empty() && e.chars().count() < MAX_EXT_CHARS_WITH_DOT => {
            (s.trim_end_matches(['.', ' ']).to_string(), format!(".{e}"))
        }
        _ => (trimmed.to_string(), String::new()),
    };

    if stem.is_empty() {
        return fallback;
    }

    prefix_if_reserved(&mut stem);

    let mut chosen: Option<String> = None;
    while !stem.is_empty() {
        let cand = format!("{stem}{ext}");
        if fits_path_limits(&cand, target_dir) {
            chosen = Some(cand);
            break;
        }
        stem.pop();
        while stem.ends_with(['.', ' ']) {
            stem.pop();
        }
        if !stem.is_empty() {
            prefix_if_reserved(&mut stem);
        }
    }

    let result = chosen.unwrap_or(fallback.clone());
    if target_dir.join(&result).parent() == Some(target_dir) {
        result
    } else {
        fallback
    }
}

pub fn parse_content_range(header: &str) -> Option<(u64, u64, Option<u64>)> {
    let trimmed = header.trim();
    if trimmed.len() < 6 || !trimmed[..6].eq_ignore_ascii_case("bytes ") {
        return None;
    }
    let rest = trimmed[6..].trim_start();
    let (range_part, total_part) = rest.split_once('/')?;
    if range_part == "*" {
        return None;
    }
    let (start_s, end_s) = range_part.split_once('-')?;
    let start: u64 = start_s.parse().ok()?;
    let end: u64 = end_s.parse().ok()?;
    if start > end {
        return None;
    }
    let total = if total_part == "*" {
        None
    } else {
        let t: u64 = total_part.parse().ok()?;
        if end >= t {
            return None;
        }
        Some(t)
    };
    Some((start, end, total))
}

pub fn is_strong_etag(etag: &str) -> bool {
    let trimmed = etag.trim();
    !trimmed.is_empty()
        && !trimmed.starts_with("W/")
        && !trimmed.starts_with("w/")
        && !trimmed.bytes().any(|b| b <= 0x1F || b == 0x7F)
}

pub fn is_disk_full_error(err: &std::io::Error) -> bool {
    if err.kind() == std::io::ErrorKind::StorageFull {
        return true;
    }
    #[cfg(windows)]
    {
        matches!(err.raw_os_error(), Some(112) | Some(39))
    }
    #[cfg(unix)]
    {
        err.raw_os_error() == Some(libc::ENOSPC)
    }
    #[cfg(not(any(windows, unix)))]
    {
        false
    }
}

pub trait DiskSpaceProvider: Send + Sync {
    fn available_bytes(&self, dir: &Path) -> Result<u64, String>;
}

pub struct OsDiskSpaceProvider;

impl DiskSpaceProvider for OsDiskSpaceProvider {
    fn available_bytes(&self, dir: &Path) -> Result<u64, String> {
        let probe = dir
            .ancestors()
            .find(|p| !p.as_os_str().is_empty() && p.exists())
            .unwrap_or(dir);

        #[cfg(windows)]
        {
            use std::os::windows::ffi::OsStrExt;
            use windows_sys::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;

            let wide: Vec<u16> = probe
                .as_os_str()
                .encode_wide()
                .chain(std::iter::once(0))
                .collect();
            let mut free_bytes_available: u64 = 0;
            let ok = unsafe {
                GetDiskFreeSpaceExW(
                    wide.as_ptr(),
                    &mut free_bytes_available,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                )
            };
            if ok == 0 {
                Err(format!(
                    "GetDiskFreeSpaceExW failed for {}: {}",
                    probe.display(),
                    std::io::Error::last_os_error()
                ))
            } else {
                Ok(free_bytes_available)
            }
        }

        #[cfg(unix)]
        {
            use std::ffi::CString;
            use std::os::unix::ffi::OsStrExt;

            let c_path = CString::new(probe.as_os_str().as_bytes())
                .map_err(|e| format!("invalid path for statvfs: {e}"))?;
            let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
            let rc = unsafe { libc::statvfs(c_path.as_ptr(), &mut stat) };
            if rc != 0 {
                Err(format!(
                    "statvfs failed for {}: {}",
                    probe.display(),
                    std::io::Error::last_os_error()
                ))
            } else {
                let block_size = if stat.f_frsize > 0 {
                    u64::from(stat.f_frsize)
                } else {
                    u64::from(stat.f_bsize)
                };
                Ok(u64::from(stat.f_bavail).saturating_mul(block_size))
            }
        }
    }
}

fn is_retryable_rename_err(err: &std::io::Error) -> bool {
    if matches!(
        err.kind(),
        std::io::ErrorKind::PermissionDenied | std::io::ErrorKind::AlreadyExists
    ) {
        return true;
    }
    #[cfg(windows)]
    {
        matches!(err.raw_os_error(), Some(5) | Some(32) | Some(33) | Some(183))
    }
    #[cfg(not(windows))]
    {
        false
    }
}

pub fn rename_with_retry(src: &Path, dst: &Path) -> std::io::Result<()> {
    let mut attempt = 0usize;
    loop {
        match std::fs::rename(src, dst) {
            Ok(()) => return Ok(()),
            Err(err) if attempt < RENAME_BACKOFF_MS.len() && is_retryable_rename_err(&err) => {
                std::thread::sleep(Duration::from_millis(RENAME_BACKOFF_MS[attempt]));
                attempt += 1;
            }
            Err(err) => return Err(err),
        }
    }
}

pub async fn rename_with_retry_async(src: &Path, dst: &Path) -> std::io::Result<()> {
    let mut attempt = 0usize;
    loop {
        match tokio::fs::rename(src, dst).await {
            Ok(()) => return Ok(()),
            Err(err) if attempt < RENAME_BACKOFF_MS.len() && is_retryable_rename_err(&err) => {
                tokio::time::sleep(Duration::from_millis(RENAME_BACKOFF_MS[attempt])).await;
                attempt += 1;
            }
            Err(err) => return Err(err),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn guard_url_allows_rd_cdn_and_blocks_evil_ip_http_credentials_control_chars() {
        assert!(validate_download_url(
            "https://download.real-debrid.com/d/ABC12345/movie.mp4",
            false
        )
        .is_ok());
        assert!(validate_download_url(
            "https://s12.download.real-debrid.com/d/XYZ98765/video.mkv",
            false
        )
        .is_ok());
        assert!(
            validate_download_url("https://cdn1.rdeb.io/d/TOKEN1234/file.mp4", false).is_ok()
        );
        assert!(validate_download_url(
            "https://S12.DOWNLOAD.REAL-DEBRID.COM/d/UPPER/file.mp4",
            false
        )
        .is_ok());

        assert!(validate_download_url(
            "https://download.real-debrid.com:443/d/ABC12345/movie.mp4",
            false
        )
        .is_ok());
        assert_eq!(
            validate_download_url("https://download.real-debrid.com:8443/d/A/b.mp4", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("https://cdn1.rdeb.io:8080/d/A/b.mp4", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("https://download.real-debrid.com.evil.com/d/A/b.mp4", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("https://download.real-debrid.com./d/A/b.mp4", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("http://download.real-debrid.com/a", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("https://127.0.0.1/a", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("https://[::1]/a", false),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("https://10.0.0.1/a", true),
            Err("host_not_allowed")
        );
        assert_eq!(
            validate_download_url("http://0.0.0.0:8080/a", true),
            Err("host_not_allowed")
        );
        assert!(validate_download_url("http://127.0.0.1:18080/file.mp4", true).is_ok());

        assert_eq!(
            validate_download_url("https://user:pass@download.real-debrid.com/a", false),
            Err("invalid_url")
        );
        assert_eq!(
            validate_download_url("https://user@download.real-debrid.com/a", false),
            Err("invalid_url")
        );
        assert_eq!(
            validate_download_url("https://download.real-debrid.com/a\r\nb", false),
            Err("invalid_url")
        );
        assert_eq!(
            validate_download_url("https://download.real-debrid.com/a\x00b", false),
            Err("invalid_url")
        );
        assert_eq!(validate_download_url("not a url", false), Err("invalid_url"));
    }

    #[test]
    fn guard_redact_download_url_hides_signature_path() {
        let r1 = redact_download_url(
            "https://s12.download.real-debrid.com/d/ABCDEFGHIJK/secret_movie.mp4?token=xyz",
        );
        assert_eq!(r1, "https://s12.download.real-debrid.com/d/ABCDEFGH…");
        assert!(!r1.contains("ABCDEFGHIJK"));
        assert!(!r1.contains("secret_movie"));
        assert!(!r1.contains("token=xyz"));

        let r2 = redact_download_url("https://cdn1.rdeb.io/files/secret/path/movie.mp4");
        assert_eq!(r2, "https://cdn1.rdeb.io/…");
        assert!(!r2.contains("secret"));

        let r3 = redact_download_url("not-a-valid-url-secret");
        assert!(!r3.contains("secret"));
    }

    #[test]
    fn guard_sanitize_filename_handles_reserved_ads_traversal_trailing_dots_and_max_path() {
        let dir = PathBuf::from(r"C:\Downloads\Movies");

        assert_eq!(
            sanitize_windows_filename("CON.mp4", "t1", &dir),
            "_CON.mp4"
        );
        assert_eq!(sanitize_windows_filename("nul", "t2", &dir), "_nul");
        assert_eq!(
            sanitize_windows_filename("com1.txt", "t3", &dir),
            "_com1.txt"
        );
        assert_eq!(
            sanitize_windows_filename("LPT¹.mkv", "t4", &dir),
            "_LPT¹.mkv"
        );
        assert_eq!(
            sanitize_windows_filename("../../evil.mp4", "t5", &dir),
            "evil.mp4"
        );
        assert_eq!(
            sanitize_windows_filename(r"a\b\..\c.mp4", "t6", &dir),
            "c.mp4"
        );
        assert_eq!(
            sanitize_windows_filename("..", "abc123", &dir),
            "download_abc123.bin"
        );
        assert_eq!(
            sanitize_windows_filename("foo.mp4:stream", "t7", &dir),
            "foo.mp4_stream"
        );
        assert_eq!(
            sanitize_windows_filename("trailing. .", "t8", &dir),
            "trailing"
        );
        assert_eq!(
            sanitize_windows_filename("stem . .mp4", "t9", &dir),
            "stem.mp4"
        );

        let long_jp = format!("{}.mp4", "あ".repeat(200));
        let sanitized = sanitize_windows_filename(&long_jp, "t10", &dir);
        assert!(sanitized.ends_with(".mp4"));
        assert!(sanitized.len() <= 200);
        let part_utf16: usize = dir
            .join(format!("{sanitized}.part"))
            .to_string_lossy()
            .encode_utf16()
            .count();
        assert!(part_utf16 <= 240, "utf16 len was {part_utf16}");
        assert_eq!(dir.join(&sanitized).parent(), Some(dir.as_path()));
    }

    #[test]
    fn guard_parse_content_range_valid_and_malformed() {
        assert_eq!(
            parse_content_range("bytes 0-999/1000"),
            Some((0, 999, Some(1000)))
        );
        assert_eq!(
            parse_content_range("Bytes 500-999/*"),
            Some((500, 999, None))
        );
        assert_eq!(
            parse_content_range("bytes 4294967296-8589934591/8589934592"),
            Some((4_294_967_296, 8_589_934_591, Some(8_589_934_592)))
        );

        assert_eq!(parse_content_range("bytes */1000"), None);
        assert_eq!(parse_content_range("items 0-10/20"), None);
        assert_eq!(parse_content_range("bytes 500-400/1000"), None);
        assert_eq!(parse_content_range("bytes 0-1000/1000"), None);
        assert_eq!(parse_content_range("bytes abc-100/200"), None);
        assert_eq!(parse_content_range(""), None);
    }

    #[test]
    fn download_guard_etag_disk_space_and_disk_full_helpers() {
        assert!(is_strong_etag("\"abc123\""));
        assert!(!is_strong_etag("W/\"abc123\""));
        assert!(!is_strong_etag("w/\"abc123\""));
        assert!(!is_strong_etag(""));

        let err_full = std::io::Error::new(std::io::ErrorKind::StorageFull, "full");
        assert!(is_disk_full_error(&err_full));
        #[cfg(windows)]
        {
            let win_full = std::io::Error::from_raw_os_error(112);
            assert!(is_disk_full_error(&win_full));
        }

        let tmp = std::env::temp_dir();
        let avail = OsDiskSpaceProvider.available_bytes(&tmp).unwrap();
        assert!(avail > 0);
    }
}
