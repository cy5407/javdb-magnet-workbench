//! Secret storage for 115 Cloud offline download cookies (`UID`, `CID`, `SEID`, `KID`).
//!
//! Mirrors [`crate::secret_store`] and [`crate::cookie_store`]:
//! - Stored in the OS credential store under `SERVICE = "JavDBMagnet"`,
//!   `ACCOUNT = "P115_COOKIES"` (Windows Credential Manager target:
//!   `P115_COOKIES.JavDBMagnet`).
//! - Never persisted to `settings.json` or `pending_torrents.json`, and never
//!   returned to the frontend WebView.
//! - Windows Credential Manager caps generic-credential blobs around ~2.5 KiB,
//!   so we strictly extract and normalize only the 4 required keys and enforce
//!   a hard [`P115_COOKIES_MAX_BYTES`] (2048 B) cap.

const ACCOUNT: &str = "P115_COOKIES";

/// Hard byte cap for 115 cookies stored in the OS keyring and forwarded to the
/// sidecar. Safely below Windows Credential Manager's ~2.5 KiB limit.
///
/// !!! KEEP IN SYNC with Python sidecar's `P115_COOKIES_MAX_BYTES`.
pub const P115_COOKIES_MAX_BYTES: usize = 2048;

/// Stable error code returned when a 115 cookie string fails validation.
/// Mirrors the sidecar's error code so frontend error classification uses one
/// string everywhere.
pub const P115_COOKIES_FORMAT_ERR: &str = "p115_cookies_invalid";

fn entry() -> Result<keyring::Entry, String> {
    let svc = crate::secret_store::keyring_service();
    keyring::Entry::new(svc.as_ref(), ACCOUNT).map_err(|e| format!("keyring entry: {e}"))
}

/// Validate and normalize a 115 Cookie header string.
///
/// Rules (must stay byte-for-byte in sync with Python `_is_valid_p115_cookies`):
/// 1. Non-empty, byte length `<= P115_COOKIES_MAX_BYTES` (2048).
/// 2. Must not contain `\r`, `\n`, or any control character (CWE-93 guard).
/// 3. Parsed as `;`-separated `k=v` pairs, must contain all four non-empty keys:
///    `UID`, `CID`, `SEID`, `KID`.
/// 4. The first `_`-separated segment of `UID` must be non-empty ASCII digits.
/// 5. Normalized output keeps ONLY those 4 pairs in canonical order:
///    `UID=<v>; CID=<v>; SEID=<v>; KID=<v>` (also verified `<= 2048` bytes).
pub fn normalize_and_validate_p115_cookies(raw: &str) -> Result<String, String> {
    if raw.len() > P115_COOKIES_MAX_BYTES || raw.chars().any(|c| c.is_control()) {
        return Err(P115_COOKIES_FORMAT_ERR.to_string());
    }
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(P115_COOKIES_FORMAT_ERR.to_string());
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
        return Err(P115_COOKIES_FORMAT_ERR.to_string());
    };
    if uid.is_empty() || cid.is_empty() || seid.is_empty() || kid.is_empty() {
        return Err(P115_COOKIES_FORMAT_ERR.to_string());
    }

    let uid_prefix = uid.split('_').next().unwrap_or("");
    if uid_prefix.is_empty() || !uid_prefix.bytes().all(|b| b.is_ascii_digit()) {
        return Err(P115_COOKIES_FORMAT_ERR.to_string());
    }

    let normalized = format!("UID={uid}; CID={cid}; SEID={seid}; KID={kid}");
    if normalized.len() > P115_COOKIES_MAX_BYTES {
        return Err(P115_COOKIES_FORMAT_ERR.to_string());
    }
    Ok(normalized)
}

/// Convenience boolean wrapper around [`normalize_and_validate_p115_cookies`].
#[allow(dead_code)]
pub fn is_valid_p115_cookies(raw: &str) -> bool {
    normalize_and_validate_p115_cookies(raw).is_ok()
}

/// Persist normalized 115 cookies to the OS keyring.
/// Empty string is treated as "delete" (mirrors [`crate::secret_store::set_rd_token`]).
/// Non-empty input is validated and normalized BEFORE touching the keyring so
/// a malformed value can never overwrite a previously-good credential.
pub fn set_p115_cookies(value: &str) -> Result<(), String> {
    if value.is_empty() {
        return delete_p115_cookies();
    }
    let normalized = normalize_and_validate_p115_cookies(value)?;
    let e = entry()?;
    e.set_password(&normalized)
        .map_err(|err| format!("keyring set: {err}"))
}

/// Read the 115 cookie string from the OS keyring. `Ok(None)` if not stored.
pub fn get_p115_cookies() -> Result<Option<String>, String> {
    let e = entry()?;
    match e.get_password() {
        Ok(s) => Ok(Some(s)),
        Err(keyring::Error::NoEntry) => Ok(None),
        Err(err) => Err(format!("keyring get: {err}")),
    }
}

/// Remove the 115 cookie entry from the OS keyring (idempotent if absent).
pub fn delete_p115_cookies() -> Result<(), String> {
    let e = entry()?;
    delete_internal(&e)
}

fn delete_internal(e: &keyring::Entry) -> Result<(), String> {
    match e.delete_credential() {
        Ok(_) | Err(keyring::Error::NoEntry) => Ok(()),
        Err(err) => Err(format!("keyring delete: {err}")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_accepts_valid_four_keys_and_strips_extras() {
        let raw = "OTHER=ignore; KID=kid999; UID=123456_A1_1700000000; CID=cid_abc; SEID=seid_xyz; EXTRA=dropme";
        let normalized = normalize_and_validate_p115_cookies(raw).expect("valid cookie");
        assert_eq!(
            normalized,
            "UID=123456_A1_1700000000; CID=cid_abc; SEID=seid_xyz; KID=kid999"
        );
        assert!(is_valid_p115_cookies(raw));
    }

    #[test]
    fn normalize_accepts_uid_with_pure_digits_no_underscore() {
        let raw = "UID=987654; CID=c1; SEID=s1; KID=k1";
        let normalized = normalize_and_validate_p115_cookies(raw).expect("valid numeric uid");
        assert_eq!(normalized, "UID=987654; CID=c1; SEID=s1; KID=k1");
    }

    #[test]
    fn normalize_rejects_empty_and_missing_keys() {
        for bad in [
            "",
            "   ",
            "UID=123_A; CID=c1; SEID=s1", // missing KID
            "UID=123_A; CID=c1; KID=k1",  // missing SEID
            "UID=123_A; SEID=s1; KID=k1", // missing CID
            "CID=c1; SEID=s1; KID=k1",    // missing UID
            "UID=123_A; CID=; SEID=s1; KID=k1", // empty CID
            "UID=123_A; CID=c1; SEID=   ; KID=k1", // whitespace SEID
            "UID=abc_A; CID=c1; SEID=s1; KID=k1",  // non-digit UID prefix
            "UID=_A; CID=c1; SEID=s1; KID=k1",     // empty UID prefix before _
        ] {
            let err = normalize_and_validate_p115_cookies(bad)
                .expect_err(&format!("must reject: {bad:?}"));
            assert_eq!(err, P115_COOKIES_FORMAT_ERR, "bad={bad:?}");
            assert!(!is_valid_p115_cookies(bad));
        }
    }

    #[test]
    fn normalize_rejects_crlf_and_control_chars() {
        for bad in [
            "UID=123_A; CID=c1; SEID=s1; KID=k1\r\nX-Injected: 1",
            "UID=123_A; CID=c1\n; SEID=s1; KID=k1",
            "UID=123_A; CID=c1\r; SEID=s1; KID=k1",
            "UID=123_A; CID=c1\0; SEID=s1; KID=k1",
            "UID=123_A; CID=c1\t; SEID=s1; KID=k1",
        ] {
            let err = normalize_and_validate_p115_cookies(bad)
                .expect_err(&format!("must reject control chars: {bad:?}"));
            assert_eq!(err, P115_COOKIES_FORMAT_ERR, "bad={bad:?}");
        }
    }

    #[test]
    fn normalize_enforces_2048_byte_exact_boundary_and_rejects_2049() {
        let prefix = "UID=123456_A1_1; CID=c1; SEID=s1; KID=";
        let exact_kid = "k".repeat(P115_COOKIES_MAX_BYTES - prefix.len());
        let exact = format!("{prefix}{exact_kid}");
        assert_eq!(exact.len(), 2048);
        let ok = normalize_and_validate_p115_cookies(&exact)
            .expect("exactly 2048 bytes must be accepted");
        assert_eq!(ok.len(), 2048);

        let over_kid = "k".repeat(P115_COOKIES_MAX_BYTES + 1 - prefix.len());
        let over = format!("{prefix}{over_kid}");
        assert_eq!(over.len(), 2049);
        let err = normalize_and_validate_p115_cookies(&over)
            .expect_err("2049 bytes must be rejected");
        assert_eq!(err, P115_COOKIES_FORMAT_ERR);
    }

    #[test]
    fn set_p115_cookies_rejects_invalid_before_touching_keyring() {
        // Invalid inputs must fail with P115_COOKIES_FORMAT_ERR before keyring::Entry::new.
        for bad in [
            "UID=abc; CID=c; SEID=s; KID=k",
            "UID=123; CID=c\r\n; SEID=s; KID=k",
            &format!("UID=123; CID=c; SEID=s; KID={}", "k".repeat(2050)),
        ] {
            let err = set_p115_cookies(bad).expect_err("must reject invalid cookie");
            assert_eq!(err, P115_COOKIES_FORMAT_ERR);
        }
    }
}
