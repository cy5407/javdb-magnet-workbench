//! Secret storage for Sehuatang (`sehuatang.org`) cookies.
//!
//! Mirrors [`crate::p115_store`] and [`crate::secret_store`]:
//! - Stored in the OS credential store under `SERVICE = "JavDBMagnet"`
//!   (or `JavDBMagnet-E2E-<id>` in debug E2E runs),
//!   `ACCOUNT = "SEHUATANG_COOKIES"` (Windows Credential Manager target:
//!   `SEHUATANG_COOKIES.JavDBMagnet`).
//! - Never persisted to `settings.json`, `sehuatang_cookies.txt`, or logs,
//!   and never returned to the frontend WebView.

const ACCOUNT: &str = "SEHUATANG_COOKIES";

/// Hard byte cap for Sehuatang cookies stored in the OS keyring and forwarded
/// to the sidecar.
///
/// !!! KEEP IN SYNC with Python sidecar's `SEHUATANG_COOKIES_MAX_BYTES`.
pub const SEHUATANG_COOKIES_MAX_BYTES: usize = 64 * 1024;

/// Stable error codes returned when a Sehuatang cookie string fails validation.
pub const SEHUATANG_COOKIES_EMPTY_ERR: &str = "sehuatang_cookies_empty";
pub const SEHUATANG_COOKIES_TOO_LARGE_ERR: &str = "sehuatang_cookies_too_large";
pub const SEHUATANG_COOKIES_INVALID_ERR: &str = "sehuatang_cookies_invalid";

fn entry() -> Result<keyring::Entry, String> {
    let svc = crate::secret_store::keyring_service();
    keyring::Entry::new(svc.as_ref(), ACCOUNT).map_err(|e| format!("keyring entry: {e}"))
}

/// Validate and normalize a Sehuatang `Cookie:` header string.
///
/// Rules:
/// 1. Must not contain `\r`, `\n`, `\0`, or any control character (CWE-93 guard).
/// 2. Byte length must be `<= SEHUATANG_COOKIES_MAX_BYTES` (65536).
/// 3. Automatically `trim()`s whitespace and strips an optional
///    case-insensitive `"cookie:"` prefix, then `trim()`s again.
/// 4. Must be non-empty (`SEHUATANG_COOKIES_EMPTY_ERR`).
/// 5. Must contain at least one `;`-separated `key=value` pair with a non-empty
///    `key` (`SEHUATANG_COOKIES_INVALID_ERR`).
pub fn normalize_and_validate_sehuatang_cookies(raw: &str) -> Result<String, String> {
    if raw.chars().any(|c| c.is_control()) {
        return Err(SEHUATANG_COOKIES_INVALID_ERR.to_string());
    }
    if raw.len() > SEHUATANG_COOKIES_MAX_BYTES {
        return Err(SEHUATANG_COOKIES_TOO_LARGE_ERR.to_string());
    }

    let mut trimmed = raw.trim();
    if let Some(prefix) = trimmed.get(..7) {
        if prefix.eq_ignore_ascii_case("cookie:") {
            trimmed = trimmed[7..].trim();
        }
    }

    if trimmed.is_empty() {
        return Err(SEHUATANG_COOKIES_EMPTY_ERR.to_string());
    }

    let has_pair = trimmed.split(';').any(|segment| {
        let seg = segment.trim();
        if let Some((k, _v)) = seg.split_once('=') {
            !k.trim().is_empty()
        } else {
            false
        }
    });
    if !has_pair {
        return Err(SEHUATANG_COOKIES_INVALID_ERR.to_string());
    }

    Ok(trimmed.to_string())
}

/// Persist normalized Sehuatang cookies to the OS keyring.
/// Input is validated and normalized BEFORE touching the keyring so a malformed
/// value can never overwrite a previously-good credential.
pub fn set_sehuatang_cookies(value: &str) -> Result<(), String> {
    let normalized = normalize_and_validate_sehuatang_cookies(value)?;
    let e = entry()?;
    e.set_password(&normalized)
        .map_err(|err| format!("keyring set: {err}"))
}

/// Read the Sehuatang cookie string from the OS keyring. `Ok(None)` if not stored.
pub fn get_sehuatang_cookies() -> Result<Option<String>, String> {
    let e = entry()?;
    match e.get_password() {
        Ok(s) => Ok(Some(s)),
        Err(keyring::Error::NoEntry) => Ok(None),
        Err(err) => Err(format!("keyring get: {err}")),
    }
}

/// Remove the Sehuatang cookie entry from the OS keyring (idempotent if absent).
pub fn delete_sehuatang_cookies() -> Result<(), String> {
    let e = entry()?;
    match e.delete_credential() {
        Ok(_) | Err(keyring::Error::NoEntry) => Ok(()),
        Err(err) => Err(format!("keyring delete: {err}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_strips_cookie_prefix_and_whitespace() {
        let raw = "  Cookie:  cPNj_2132_auth=abc123; _safe=xyz  ";
        let normalized =
            normalize_and_validate_sehuatang_cookies(raw).expect("valid cookie must succeed");
        assert_eq!(normalized, "cPNj_2132_auth=abc123; _safe=xyz");

        let lower = "cookie:foo=bar";
        assert_eq!(
            normalize_and_validate_sehuatang_cookies(lower).unwrap(),
            "foo=bar"
        );
    }

    #[test]
    fn normalize_rejects_empty_and_missing_equals() {
        for empty in ["", "   ", "Cookie:", "cookie:   "] {
            let err = normalize_and_validate_sehuatang_cookies(empty)
                .expect_err(&format!("must reject empty: {empty:?}"));
            assert_eq!(err, SEHUATANG_COOKIES_EMPTY_ERR, "empty={empty:?}");
        }

        for invalid in ["no_equals_here", ";;;", "=only_value", "  =abc ; =def "] {
            let err = normalize_and_validate_sehuatang_cookies(invalid)
                .expect_err(&format!("must reject invalid: {invalid:?}"));
            assert_eq!(err, SEHUATANG_COOKIES_INVALID_ERR, "invalid={invalid:?}");
        }
    }

    #[test]
    fn normalize_rejects_crlf_and_control_chars() {
        for bad in [
            "a=1\r\nX-Injected: 1",
            "a=1\nb=2",
            "a=1\rb=2",
            "a=1\0b=2",
            "a=1\tb=2",
        ] {
            let err = normalize_and_validate_sehuatang_cookies(bad)
                .expect_err(&format!("must reject control chars: {bad:?}"));
            assert_eq!(err, SEHUATANG_COOKIES_INVALID_ERR, "bad={bad:?}");
        }
    }

    #[test]
    fn normalize_enforces_64kib_exact_boundary() {
        let prefix = "cPNj_2132_auth=";
        let exact_val = "a".repeat(SEHUATANG_COOKIES_MAX_BYTES - prefix.len());
        let exact = format!("{prefix}{exact_val}");
        assert_eq!(exact.len(), SEHUATANG_COOKIES_MAX_BYTES);
        let ok = normalize_and_validate_sehuatang_cookies(&exact)
            .expect("exactly 64 KiB must be accepted");
        assert_eq!(ok.len(), SEHUATANG_COOKIES_MAX_BYTES);

        let over_val = "a".repeat(SEHUATANG_COOKIES_MAX_BYTES + 1 - prefix.len());
        let over = format!("{prefix}{over_val}");
        assert_eq!(over.len(), SEHUATANG_COOKIES_MAX_BYTES + 1);
        let err = normalize_and_validate_sehuatang_cookies(&over)
            .expect_err("64 KiB + 1 must be rejected");
        assert_eq!(err, SEHUATANG_COOKIES_TOO_LARGE_ERR);
    }

    #[test]
    fn set_sehuatang_cookies_rejects_invalid_before_touching_keyring() {
        assert_eq!(
            set_sehuatang_cookies("").expect_err("empty must reject"),
            SEHUATANG_COOKIES_EMPTY_ERR
        );
        assert_eq!(
            set_sehuatang_cookies("not_a_pair").expect_err("missing equals must reject"),
            SEHUATANG_COOKIES_INVALID_ERR
        );
        assert_eq!(
            set_sehuatang_cookies("a=1\r\n").expect_err("CRLF must reject"),
            SEHUATANG_COOKIES_INVALID_ERR
        );
        let over = format!("a={}", "x".repeat(SEHUATANG_COOKIES_MAX_BYTES));
        assert_eq!(
            set_sehuatang_cookies(&over).expect_err("oversized must reject"),
            SEHUATANG_COOKIES_TOO_LARGE_ERR
        );
    }
}
