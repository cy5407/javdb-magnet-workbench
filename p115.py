"""115 雲端離線下載與 QR Code 登入模組（純 requests，零新增依賴）。

涵蓋：
- QR Code 三步登入（取 token、長輪詢狀態、換取 Cookie）
- Cookie 4 鍵驗證與正規化（UID / CID / SEID / KID，上限 2048 bytes）
- ed2k:// 線性解析、去重正規化與遮蔽
- 離線下載批次送出（ac=space + ac=add_task_urls）與進度查詢（ac=task_lists）
- 嚴格日誌脫敏（Headers / Form / Query / 回應 Body 均不外洩憑證與完整 ed2k://）
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from typing import Any, Optional

import requests

from app_logging import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Base URLs（抽為模組常數以利冒煙驗證與調整）
# ---------------------------------------------------------------------------

QRCODE_API_BASE = "https://qrcodeapi.115.com"
PASSPORT_API_BASE = "https://passportapi.115.com"
OFFLINE_API_BASE = "https://115.com"


def _is_loopback_http_url(val: str) -> bool:
    """Strict loopback allowlist for E2E test URL overrides.

    Accepts ONLY ``http://127.0.0.1:<port>...`` or ``http://localhost:<port>...``
    without credentials, backslashes, query/fragment, control characters, or
    ``..`` path traversal segments.
    """
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s or "\\" in s or any(ord(c) < 0x20 or ord(c) == 0x7F for c in s):
        return False
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return False
    if parsed.scheme != "http":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.params or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None or not (1 <= port <= 65535):
        return False
    if ".." in parsed.path.split("/"):
        return False
    return True


def _resolve_p115_base(env_key: str, default_base: str) -> str:
    override = os.environ.get(env_key, "").strip()
    if override and _is_loopback_http_url(override):
        return override.rstrip("/")
    return default_base

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_REFERER = "https://115.com/"

# ---------------------------------------------------------------------------
# 邊界常數（Python / Rust / TS 三端同步）
# ---------------------------------------------------------------------------

P115_COOKIES_MAX_BYTES = 2048
ALLOWED_P115_QR_APPS = ("tv", "linux", "mac", "windows")
DEFAULT_P115_QR_APP = "tv"
MAX_P115_WP_PATH_ID_LEN = 32
MAX_REGISTER_ED2K = 1000
MAX_ED2K_URI_LEN = 4096
MAX_ED2K_FILE_SIZE = 9007199254740991  # 2^53 - 1
MAX_P115_BATCH_SIZE = 20
P115_QR_POLL_HTTP_TIMEOUT_SECS = 10.0
P115_QR_POLL_DEADLINE_SECS = 15.0
P115_API_DEADLINE_SECS = 40.0
P115_TASK_LIST_MIN_PAGE = 1
P115_TASK_LIST_MAX_PAGE = 100

P115_REQUIRED_COOKIE_KEYS = ("UID", "CID", "SEID", "KID")

_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_QUOTA_ERRCODES = frozenset({10007, 10009, 10010})
_CIRCUIT_BREAK_CODES = frozenset({
    "p115_auth_expired",
    "p115_captcha_required",
    "p115_rate_limited",
    "p115_quota_exceeded",
})
_NETWORK_RETRY_BACKOFFS = (2.0, 5.0)

_TASK_STATUS_MAP = {
    -1: "failed",
    0: "queued",
    1: "downloading",
    2: "completed",
    3: "parsing",
    4: "parsing",
}

_QR_POLL_STATUS_MAP = {
    0: "waiting",
    1: "scanned",
    2: "confirmed",
    -2: "cancelled",
}

_SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
_SENSITIVE_FIELDS = frozenset({"account", "sign", "url"})

_REDACT_COOKIE_KV_RX = re.compile(
    r"\b(?:UID|CID|SEID|KID)\s*=\s*[^;\s,]+",
    re.IGNORECASE,
)
_REDACT_ED2K_RX = re.compile(r"ed2k://\S+", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class P115Error(Exception):
    """Structured 115 API error carrying a stable RPC error code."""

    def __init__(self, code: str, message: str, errcode: int | None = None):
        self.code = code
        self.message = redact_text(message)
        self.errcode = errcode
        super().__init__(self.message)


# ---------------------------------------------------------------------------
# Redaction helpers
# ---------------------------------------------------------------------------

def redact_text(text: str, limit: int = 160) -> str:
    """Redact any 115 cookie pairs or ed2k URIs from text and truncate."""
    if not text:
        return ""
    cleaned = _REDACT_COOKIE_KV_RX.sub("<redacted>", str(text))
    cleaned = _REDACT_ED2K_RX.sub("<redacted>", cleaned)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:limit]


def _truncate_log_val(value: Any, limit: int = 80) -> str:
    s = redact_text(str(value), limit=limit)
    return s


def _redact_field(key: str, value: Any) -> str:
    k_lower = str(key).lower()
    if k_lower in _SENSITIVE_FIELDS or k_lower.startswith("url["):
        return "<redacted>"
    return _truncate_log_val(value)


def _redact_header_field(name: str, value: Any) -> str:
    if str(name).lower() in _SENSITIVE_HEADERS:
        return "<redacted>"
    return _truncate_log_val(value)


def _redact_log_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Produce a redacted copy of request kwargs for debug logging."""
    out: dict[str, Any] = {}
    if "params" in kwargs and isinstance(kwargs["params"], dict):
        out["params"] = {k: _redact_field(k, v) for k, v in kwargs["params"].items()}
    if "data" in kwargs and isinstance(kwargs["data"], dict):
        out["data"] = {k: _redact_field(k, v) for k, v in kwargs["data"].items()}
    if "headers" in kwargs and isinstance(kwargs["headers"], dict):
        out["headers"] = {k: _redact_header_field(k, v) for k, v in kwargs["headers"].items()}
    return out


# ---------------------------------------------------------------------------
# Cookie validation, normalization & UID masking
# ---------------------------------------------------------------------------

def _has_control_chars(s: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in s)


def extract_p115_uid_number(uid_value: str) -> str:
    """Return the numeric UID prefix before the first `_`, or '' if invalid."""
    if not isinstance(uid_value, str) or not uid_value:
        return ""
    first = uid_value.split("_", 1)[0]
    if first and first.isascii() and first.isdigit():
        return first
    return ""


def mask_p115_uid(uid_value: str) -> str:
    """Mask numeric 115 UID for safe UI display (e.g. '12345678_A1' -> '123***78')."""
    num = extract_p115_uid_number(uid_value)
    if not num:
        return ""
    if len(num) <= 2:
        return "***"
    if len(num) <= 4:
        return f"{num[0]}***"
    return f"{num[:3]}***{num[-2:]}"


def format_p115_cookie_header(cookies: dict[str, str]) -> str:
    """Format the 4 canonical 115 cookie keys in stable order."""
    return "; ".join(f"{k}={cookies[k]}" for k in P115_REQUIRED_COOKIE_KEYS)


def parse_and_validate_p115_cookies(raw: str) -> tuple[dict[str, str], str] | None:
    """Validate and normalize a 115 cookie string into (4-key dict, header).

    Rules (must stay verbatim-synced with Rust p115_store::normalize_and_validate_p115_cookies):
    1. Non-empty string, UTF-8 byte length <= P115_COOKIES_MAX_BYTES (2048).
    2. No CR, LF, or ASCII control characters (prevents CWE-93 header injection).
    3. Split by `;` into `k=v` pairs; must contain non-empty UID, CID, SEID, KID.
    4. UID prefix before `_` must be pure ASCII digits.
    5. Keep only those 4 keys in canonical order; drop all other keys.
    """
    if not isinstance(raw, str):
        return None
    if len(raw.encode("utf-8")) > P115_COOKIES_MAX_BYTES:
        return None
    if _has_control_chars(raw):
        return None
    stripped = raw.strip()
    if not stripped:
        return None

    parsed: dict[str, str] = {}
    for pair in stripped.split(";"):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k in P115_REQUIRED_COOKIE_KEYS and v:
            parsed[k] = v

    for req_key in P115_REQUIRED_COOKIE_KEYS:
        if req_key not in parsed or not parsed[req_key]:
            return None

    if not extract_p115_uid_number(parsed["UID"]):
        return None

    canonical = {k: parsed[k] for k in P115_REQUIRED_COOKIE_KEYS}
    header = format_p115_cookie_header(canonical)
    if len(header.encode("utf-8")) > P115_COOKIES_MAX_BYTES:
        return None
    return canonical, header


def is_valid_p115_cookies(raw: str) -> bool:
    return parse_and_validate_p115_cookies(raw) is not None


def is_valid_wp_path_id(value: str) -> bool:
    if not isinstance(value, str):
        return False
    if value == "":
        return True
    return len(value) <= MAX_P115_WP_PATH_ID_LEN and value.isascii() and value.isdigit()


# ---------------------------------------------------------------------------
# ed2k:// linear parsing, dedupe key & redaction
# ---------------------------------------------------------------------------

def redact_ed2k(name: str, size_bytes: int, md4_lower: str) -> str:
    """Format redacted ed2k URI safe for frontend state and logs."""
    name_trunc = name[:40]
    return f"ed2k://|file|{name_trunc}|{size_bytes}|{md4_lower[:8]}...|/"


def parse_ed2k_uri(raw: str) -> dict[str, Any] | None:
    """Linearly validate and parse an ed2k://|file|...|/ URI.

    Returns dict with keys: uri, name, size_bytes, md4, dedupe_key, redacted;
    or None if invalid.
    """
    if not isinstance(raw, str):
        return None
    if "\r" in raw or "\n" in raw:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if len(s.encode("utf-8")) > MAX_ED2K_URI_LEN:
            return None
    except UnicodeEncodeError:
        return None
    if not s.lower().startswith("ed2k://|file|"):
        return None
    if not s.endswith("/"):
        return None

    parts = s.split("|")
    if len(parts) < 6:
        return None
    if parts[0].lower() != "ed2k://" or parts[1].lower() != "file":
        return None

    raw_name = parts[2]
    size_str = parts[3]
    md4 = parts[4]

    if not raw_name:
        return None
    if not size_str or not size_str.isascii() or not size_str.isdigit():
        return None
    size_bytes = int(size_str, 10)
    if size_bytes < 1 or size_bytes > MAX_ED2K_FILE_SIZE:
        return None
    if len(md4) != 32 or not all(c in _HEX_CHARS for c in md4):
        return None

    name = urllib.parse.unquote(raw_name)
    md4_lower = md4.lower()
    return {
        "uri": s,
        "name": name,
        "size_bytes": size_bytes,
        "md4": md4_lower,
        "dedupe_key": f"ed2k:{md4_lower}:{size_bytes}",
        "redacted": redact_ed2k(name, size_bytes, md4_lower),
    }


# ---------------------------------------------------------------------------
# Upstream error classification helpers
# ---------------------------------------------------------------------------

def _safe_int(value: Any, default: int = 0) -> int:
    if type(value) is int:
        return value
    if isinstance(value, str):
        s = value.strip()
        if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
            try:
                return int(s, 10)
            except ValueError:
                return default
    return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _extract_errcode(obj: dict[str, Any]) -> int:
    for key in ("errcode", "errno", "code"):
        val = obj.get(key)
        if val is not None and val != "":
            parsed = _safe_int(val, 0)
            if parsed != 0:
                return parsed
    return 0


def _extract_errmsg(obj: dict[str, Any]) -> str:
    for key in ("error_msg", "message", "msg", "error"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return redact_text(val)
    return ""


def _classify_upstream_error(errcode: int, message: str) -> str:
    """Classify a 115 JSON error into a stable RPC error code."""
    msg_lower = (message or "").lower()
    if errcode == 99 or "请重新登录" in message or "重新登录" in message:
        return "p115_auth_expired"
    if errcode == 911:
        return "p115_captcha_required"
    if "已达到当前访问上限" in message or "访问上限" in message or "rate limit" in msg_lower:
        return "p115_rate_limited"
    if errcode in _QUOTA_ERRCODES:
        return "p115_quota_exceeded"
    if errcode == 10004:
        return "p115_invalid_request"
    return "p115_upstream_error"


# ---------------------------------------------------------------------------
# P115Client
# ---------------------------------------------------------------------------

OFFLINE_SIGN_CACHE_TTL_SECS = 45.0


class P115Client:
    """Lightweight HTTP client for 115 QR login and offline download APIs."""

    def __init__(
        self,
        cookies: Optional[dict[str, str]] = None,
        deadline: Optional[float] = None,
        session: Optional[requests.Session] = None,
        sign_cache: Optional[dict[str, Any]] = None,
    ):
        self.cookies: dict[str, str] = dict(cookies) if cookies else {}
        self.deadline = deadline
        self._sign_cache: dict[str, Any] = sign_cache if sign_cache is not None else {}
        if session is not None:
            self.session = session
            self._shared_session = True
        else:
            self.session = requests.Session()
            self._shared_session = False

        self.session.headers["User-Agent"] = DEFAULT_USER_AGENT
        self.session.headers["Referer"] = DEFAULT_REFERER

        if self.cookies and all(k in self.cookies for k in P115_REQUIRED_COOKIE_KEYS):
            self.session.headers["Cookie"] = format_p115_cookie_header(self.cookies)

    def close(self) -> None:
        if not getattr(self, "_shared_session", False):
            self.session.close()

    def _uid_number(self) -> str:
        uid = extract_p115_uid_number(self.cookies.get("UID", ""))
        if not uid:
            raise P115Error("p115_not_logged_in", "115 cookies not configured")
        return uid

    def _remaining_timeout(self, cap: float, deadline: Optional[float] = None) -> float:
        dl = deadline if deadline is not None else self.deadline
        if dl is None:
            return cap
        remaining = dl - time.monotonic()
        if remaining <= 0:
            raise P115Error("p115_network", "request exceeded deadline")
        return min(cap, max(0.001, remaining))

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        timeout_cap: float = 20.0,
        allow_network_retry: bool = True,
        auth_required: bool = False,
        deadline: Optional[float] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        dl = deadline if deadline is not None else self.deadline
        max_retries = len(_NETWORK_RETRY_BACKOFFS) if allow_network_retry else 0

        for attempt in range(max_retries + 1):
            http_timeout = self._remaining_timeout(timeout_cap, dl)
            logger.debug("→ 115 %s %s %s", method, url, _redact_log_kwargs(kwargs))
            try:
                resp = self.session.request(
                    method,
                    url,
                    timeout=http_timeout,
                    allow_redirects=False,
                    **kwargs,
                )
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt < max_retries:
                    backoff = _NETWORK_RETRY_BACKOFFS[attempt]
                    if dl is not None:
                        remaining = dl - time.monotonic()
                        if remaining <= 0:
                            raise P115Error("p115_network", f"network error: {type(exc).__name__}")
                        backoff = min(backoff, max(0.0, remaining))
                    logger.warning("115 network error (%s), retry %d/%d", type(exc).__name__, attempt + 1, max_retries)
                    if backoff > 0:
                        time.sleep(backoff)
                    continue
                raise P115Error("p115_network", f"network error: {type(exc).__name__}")

            logger.debug("← 115 HTTP %s (%d bytes)", resp.status_code, len(resp.content or b""))

            if resp.status_code in (401, 405):
                logger.warning("115 HTTP %s auth expired on %s %s", resp.status_code, method, url)
                raise P115Error("p115_auth_expired", f"HTTP {resp.status_code}: auth expired")
            if resp.status_code == 429:
                logger.warning("115 HTTP 429 rate limited on %s %s", method, url)
                raise P115Error("p115_rate_limited", "HTTP 429: rate limited")
            if 500 <= resp.status_code < 600:
                if attempt < max_retries:
                    backoff = _NETWORK_RETRY_BACKOFFS[attempt]
                    if dl is not None:
                        remaining = dl - time.monotonic()
                        if remaining <= 0:
                            raise P115Error("p115_network", f"HTTP {resp.status_code}: upstream unavailable")
                        backoff = min(backoff, max(0.0, remaining))
                    logger.warning("115 HTTP %s, retry %d/%d", resp.status_code, attempt + 1, max_retries)
                    if backoff > 0:
                        time.sleep(backoff)
                    continue
                logger.warning("115 HTTP %s upstream unavailable on %s %s", resp.status_code, method, url)
                raise P115Error("p115_network", f"HTTP {resp.status_code}: upstream unavailable")
            if 300 <= resp.status_code < 400:
                if auth_required:
                    logger.warning("115 HTTP %s auth expired (redirect) on %s %s", resp.status_code, method, url)
                    raise P115Error("p115_auth_expired", f"HTTP {resp.status_code}: auth expired (redirect)")
                logger.warning("115 HTTP %s unexpected redirect on %s %s", resp.status_code, method, url)
                raise P115Error("p115_upstream_error", f"HTTP {resp.status_code}: unexpected redirect")
            if not resp.ok:
                logger.warning("115 HTTP %s upstream error on %s %s", resp.status_code, method, url)
                raise P115Error("p115_upstream_error", f"HTTP {resp.status_code}: upstream error")

            try:
                data = resp.json()
            except Exception:
                logger.warning("115 invalid JSON response on %s %s", method, url)
                raise P115Error("p115_upstream_error", "invalid JSON response from 115")

            if not isinstance(data, dict):
                raise P115Error("p115_upstream_error", "unexpected JSON payload from 115")
            return data

        raise P115Error("p115_network", "network retries exhausted")

    # -----------------------------------------------------------------------
    # QR Login
    # -----------------------------------------------------------------------

    def qr_start(self) -> dict[str, Any]:
        base = _resolve_p115_base("JAVDB_TEST_P115_QRCODE_BASE", QRCODE_API_BASE)
        url = f"{base}/api/1.0/web/1.0/token/"
        payload = self._request_json("GET", url)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise P115Error("p115_upstream_error", "missing data in qr token response")
        uid = data.get("uid")
        sign = data.get("sign")
        qrcode = data.get("qrcode")
        ts = _safe_int(data.get("time"), 0)
        if not (isinstance(uid, str) and uid and isinstance(sign, str) and sign and isinstance(qrcode, str) and qrcode and ts > 0):
            raise P115Error("p115_upstream_error", "incomplete qr token fields")
        return {
            "uid": uid,
            "time": ts,
            "sign": sign,
            "qrcode": qrcode,
        }

    def qr_poll(self, uid: str, ts: int, sign: str) -> dict[str, Any]:
        """Single bounded long-poll. ReadTimeout is normal and maps to waiting."""
        base = _resolve_p115_base("JAVDB_TEST_P115_QRCODE_BASE", QRCODE_API_BASE)
        url = f"{base}/get/status/"
        dl = self.deadline if self.deadline is not None else (time.monotonic() + P115_QR_POLL_DEADLINE_SECS)
        http_timeout = self._remaining_timeout(P115_QR_POLL_HTTP_TIMEOUT_SECS, dl)
        params = {"uid": uid, "time": ts, "sign": sign}
        logger.debug("→ 115 GET %s %s", url, _redact_log_kwargs({"params": params}))
        try:
            resp = self.session.request(
                "GET",
                url,
                params=params,
                timeout=http_timeout,
                allow_redirects=False,
            )
        except requests.ReadTimeout:
            logger.debug("← 115 qr_poll ReadTimeout -> waiting")
            return {"status": "waiting", "raw_status": 0}
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise P115Error("p115_network", f"qr poll network error: {type(exc).__name__}")

        logger.debug("← 115 HTTP %s (%d bytes)", resp.status_code, len(resp.content or b""))
        if not resp.ok:
            if 500 <= resp.status_code < 600:
                raise P115Error("p115_network", f"HTTP {resp.status_code}")
            raise P115Error("p115_upstream_error", f"HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except Exception:
            raise P115Error("p115_upstream_error", "invalid JSON from qr poll")
        if not isinstance(payload, dict):
            raise P115Error("p115_upstream_error", "unexpected JSON from qr poll")

        code = _safe_int(payload.get("code"), 0)
        if code == 40199002:
            return {"status": "expired", "raw_status": None}

        data = payload.get("data")
        if not isinstance(data, dict):
            if payload.get("state") == 0:
                return {"status": "expired", "raw_status": None}
            raise P115Error("p115_upstream_error", "missing data in qr poll response")

        raw_status = _safe_int(data.get("status"), 0)
        status = _QR_POLL_STATUS_MAP.get(raw_status, "expired" if raw_status < 0 else "waiting")
        return {"status": status, "raw_status": raw_status}

    def qr_exchange(self, uid: str, app: str) -> dict[str, Any]:
        """Pure token exchange: returns normalized cookie_header without mutating state."""
        if app not in ALLOWED_P115_QR_APPS:
            raise P115Error("bad_request", f"unsupported qr app: {app}")
        base = _resolve_p115_base("JAVDB_TEST_P115_PASSPORT_BASE", PASSPORT_API_BASE)
        url = f"{base}/app/1.0/{app}/1.0/login/qrcode/"
        payload = self._request_json(
            "POST",
            url,
            data={"account": uid, "app": app},
            allow_network_retry=False,
        )
        code = _safe_int(payload.get("code"), 0)
        if code == 40199002 or payload.get("state") == 0:
            raise P115Error("p115_qr_expired", "qr token expired or invalid", errcode=code or None)

        data = payload.get("data")
        cookie_obj = data.get("cookie") if isinstance(data, dict) else None
        if not isinstance(cookie_obj, dict):
            raise P115Error("p115_cookies_invalid", "missing cookie object in exchange response")

        pairs = []
        for k in P115_REQUIRED_COOKIE_KEYS:
            v = cookie_obj.get(k)
            if not isinstance(v, str) or not v.strip():
                raise P115Error("p115_cookies_invalid", f"missing required cookie key: {k}")
            pairs.append(f"{k}={v.strip()}")
        raw_header = "; ".join(pairs)
        validated = parse_and_validate_p115_cookies(raw_header)
        if validated is None:
            raise P115Error("p115_cookies_invalid", "exchanged cookies failed validation")

        canonical_dict, cookie_header = validated
        return {
            "cookie_header": cookie_header,
            "uid_masked": mask_p115_uid(canonical_dict["UID"]),
            "app": app,
        }

    # -----------------------------------------------------------------------
    # Offline sign & session check
    # -----------------------------------------------------------------------

    def _fetch_offline_space(self) -> tuple[str, int]:
        base = _resolve_p115_base("JAVDB_TEST_P115_OFFLINE_BASE", OFFLINE_API_BASE)
        url = f"{base}/?ct=offline&ac=space"
        payload = self._request_json("GET", url, auth_required=True)
        if payload.get("state") is False:
            errcode = _extract_errcode(payload)
            msg = _extract_errmsg(payload)
            code = _classify_upstream_error(errcode, msg)
            raise P115Error(code, msg or f"offline space failed (errcode={errcode})", errcode=errcode or None)
        sign = payload.get("sign")
        ts = _safe_int(payload.get("time"), int(time.time()))
        if not isinstance(sign, str) or not sign.strip():
            raise P115Error("p115_auth_expired", "offline space returned no valid sign")
        return sign.strip(), ts

    def invalidate_sign_cache(self) -> None:
        self._sign_cache.clear()

    def _get_offline_space(self, force_refresh: bool = False) -> tuple[str, int]:
        if not force_refresh:
            cached_sign = self._sign_cache.get("sign")
            cached_ts = self._sign_cache.get("ts")
            fetched_mono = self._sign_cache.get("fetched_monotonic")
            if (
                isinstance(cached_sign, str)
                and cached_sign
                and isinstance(cached_ts, int)
                and isinstance(fetched_mono, (int, float))
                and (time.monotonic() - fetched_mono) < OFFLINE_SIGN_CACHE_TTL_SECS
            ):
                return cached_sign, cached_ts
        sign, ts = self._fetch_offline_space()
        self._sign_cache["sign"] = sign
        self._sign_cache["ts"] = ts
        self._sign_cache["fetched_monotonic"] = time.monotonic()
        return sign, ts

    def check_session(self) -> dict[str, Any]:
        uid_raw = self.cookies.get("UID", "")
        self._uid_number()
        sign, _ = self._fetch_offline_space()
        return {
            "valid": True,
            "uid_masked": mask_p115_uid(uid_raw),
            "has_sign": bool(sign),
        }

    # -----------------------------------------------------------------------
    # Offline add & task list
    # -----------------------------------------------------------------------

    def add_offline_urls(
        self,
        items: list[tuple[str, str]],
        wp_path_id: str = "",
    ) -> dict[str, Any]:
        """Submit a batch of (handle_id, ed2k_uri) to 115 offline download."""
        uid_num = self._uid_number()
        base = _resolve_p115_base("JAVDB_TEST_P115_OFFLINE_BASE", OFFLINE_API_BASE)
        url = f"{base}/web/lixian/?ct=lixian&ac=add_task_urls"

        for sign_attempt in range(2):
            sign, ts = self._get_offline_space(force_refresh=(sign_attempt > 0))
            form: dict[str, Any] = {
                "uid": uid_num,
                "sign": sign,
                "time": ts,
            }
            if wp_path_id:
                form["wp_path_id"] = wp_path_id
                form["savepath"] = ""
            for idx, (_, uri) in enumerate(items):
                form[f"url[{idx}]"] = uri

            payload = self._request_json("POST", url, data=form, auth_required=True)

            if payload.get("state") is False:
                errcode = _extract_errcode(payload)
                msg = _extract_errmsg(payload)
                logger.warning("115 add_task_urls rejected: errcode=%s msg=%s", errcode, msg)
                if errcode == 10004 and sign_attempt == 0:
                    logger.warning("115 offline sign expired (10004), refreshing ac=space once")
                    self.invalidate_sign_cache()
                    continue
                if errcode == 10008:
                    logger.info(
                        "115 add_task_urls batch all already_exists (top-level 10008): sent=%d wp_path_id=%s",
                        len(items),
                        wp_path_id or "<default>",
                    )
                    return {
                        "results": [
                            {
                                "handle_id": hid,
                                "status": "already_exists",
                                "info_hash": "",
                                "errcode": 10008,
                                "message": "",
                            }
                            for hid, _ in items
                        ],
                        "circuit_break": None,
                    }
                code = _classify_upstream_error(errcode, msg)
                raise P115Error(code, msg or f"add_task_urls failed (errcode={errcode})", errcode=errcode or None)

            raw_results = payload.get("result")
            if not isinstance(raw_results, list):
                raw_results = []
            if len(raw_results) != len(items):
                logger.warning(
                    "115 add_task_urls result length mismatch: sent=%d received=%d",
                    len(items),
                    len(raw_results),
                )

            results: list[dict[str, Any]] = []
            circuit_break: str | None = None
            added_count = 0
            exists_count = 0
            failed_count = 0

            for idx, (handle_id, _) in enumerate(items):
                item_obj = raw_results[idx] if idx < len(raw_results) and isinstance(raw_results[idx], dict) else {}
                item_state = item_obj.get("state")
                item_errcode = _extract_errcode(item_obj)
                item_msg = _extract_errmsg(item_obj)
                info_hash = str(item_obj.get("info_hash") or "")

                if item_state is True:
                    added_count += 1
                    results.append({
                        "handle_id": handle_id,
                        "status": "added",
                        "info_hash": info_hash,
                        "errcode": 0,
                        "message": "",
                    })
                elif item_errcode == 10008:
                    exists_count += 1
                    results.append({
                        "handle_id": handle_id,
                        "status": "already_exists",
                        "info_hash": info_hash,
                        "errcode": 10008,
                        "message": "",
                    })
                else:
                    failed_count += 1
                    logger.warning(
                        "115 add_task_urls item[%d] failed: errcode=%s msg=%s",
                        idx,
                        item_errcode,
                        item_msg,
                    )
                    results.append({
                        "handle_id": handle_id,
                        "status": "failed",
                        "info_hash": info_hash,
                        "errcode": item_errcode,
                        "message": item_msg,
                    })
                    classified = _classify_upstream_error(item_errcode, item_msg)
                    if classified in _CIRCUIT_BREAK_CODES and circuit_break is None:
                        circuit_break = classified

            logger.info(
                "115 add_task_urls batch done: sent=%d added=%d already_exists=%d failed=%d wp_path_id=%s circuit_break=%s",
                len(items),
                added_count,
                exists_count,
                failed_count,
                wp_path_id or "<default>",
                circuit_break or "none",
            )
            return {
                "results": results,
                "circuit_break": circuit_break,
            }

        raise P115Error("p115_invalid_request", "sign refresh retry exhausted")

    def task_list(self, page: int = 1) -> dict[str, Any]:
        uid_num = self._uid_number()
        sign, ts = self._fetch_offline_space()
        base = _resolve_p115_base("JAVDB_TEST_P115_OFFLINE_BASE", OFFLINE_API_BASE)
        url = f"{base}/web/lixian/?ct=lixian&ac=task_lists"
        payload = self._request_json(
            "POST",
            url,
            data={"page": page, "uid": uid_num, "sign": sign, "time": ts},
            auth_required=True,
        )
        if payload.get("state") is False:
            errcode = _extract_errcode(payload)
            msg = _extract_errmsg(payload)
            code = _classify_upstream_error(errcode, msg)
            raise P115Error(code, msg or f"task_lists failed (errcode={errcode})", errcode=errcode or None)

        raw_tasks = payload.get("tasks")
        if not isinstance(raw_tasks, list):
            raw_tasks = []

        tasks_out: list[dict[str, Any]] = []
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            raw_status = _safe_int(t.get("status"), 0)
            tasks_out.append({
                "info_hash": str(t.get("info_hash") or ""),
                "name": str(t.get("name") or ""),
                "size_bytes": _safe_int(t.get("size"), 0),
                "status": _TASK_STATUS_MAP.get(raw_status, "unknown"),
                "raw_status": raw_status,
                "percent_done": _safe_float(t.get("percentDone"), 0.0),
                "file_id": str(t.get("file_id") or ""),
            })

        return {
            "page": _safe_int(payload.get("page"), page),
            "page_count": _safe_int(payload.get("page_count"), 0),
            "count": _safe_int(payload.get("count"), len(tasks_out)),
            "tasks": tasks_out,
        }
