"""JavDB / Real-Debrid sidecar daemon.

JSON-lines protocol over stdin/stdout. One JSON object per line, UTF-8.

M3 commands implemented:
    hello, handshake, ping, fetch_javdb, resolve_magnet, resolve_magnets,
    forget_magnets, register_magnets, update_settings, shutdown, cancel.

M5 commands implemented:
    rd_user, rd_set_token, rd_send_magnet, rd_check_pending.
    Per-magnet (singular) shape so the Rust caller can drive a batch loop
    with progress events, cancellation between items, and dynamic pacing.
    Pending state lives on the Rust side; the sidecar is stateless beyond
    the single in-flight magnet handle table from M3.

Stderr is for diagnostics only; it must NEVER contain cookies, RD token,
full magnet URIs, or full traceback. Internal exceptions are caught at
the dispatch boundary and rendered as redacted error envelopes on stdout.

The handshake's `paths.log_dir` field is parsed and stored but is NOT
re-applied to logging at runtime (logging is set up before handshake is
read so the daemon can emit log lines about its own startup). The Rust
caller controls log_dir via the JAVDB_LOG_DIR environment variable.
"""

import argparse
import concurrent.futures
import errno
import inspect
import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import IO, Any, Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # pragma: no cover — module-init path tweak, runs once on import
    sys.path.insert(0, str(ROOT))

# Daemon-boundary responsibility: ensure stdio speaks UTF-8 on Windows
# (e.g. cp950) so CJK/emoji titles, magnets, and ed2k URIs never corrupt.
# Keep this OUT of javdb_scraper.py — that's a pure library.
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if _stream and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

from javdb_scraper import JavDBSessionPool, create_session, fetch_magnets, parse_size_gb  # noqa: E402
import p115  # noqa: E402
import rd_outcome_log  # noqa: E402
import sehuatang_scraper  # noqa: E402

PROTOCOL_VERSION = 1
SIDECAR_VERSION = "0.1.0"
_MAX_SIDECAR_WORKERS = 24
_MAX_JAVDB_WORKERS = 24
_MAX_RD_WORKERS = 12
_CONCURRENT_COMMANDS = frozenset({"fetch_javdb", "fetch_sehuatang", "rd_send_magnet", "rd_check_pending"})
MAX_FETCH_RETRY_AFTER_SECONDS = 60.0
SEHUATANG_COOKIES_MAX_BYTES = sehuatang_scraper.SEHUATANG_COOKIES_MAX_BYTES

# Per-call input limits to prevent attacker-controlled HTML / IPC payloads
# from ballooning state.magnets. Numbers calibrated to comfortably exceed
# any legitimate JavDB detail page (rarely >20 magnets/page) while bounding
# memory: 1000 magnets × 4096 bytes ≈ 4 MiB worst-case per fetch.
MAX_FETCH_MAGNETS = 1000      # cap on magnets returned by one cmd_fetch_javdb
MAX_REGISTER_MAGNETS = 1000   # cap on magnets accepted by one cmd_register_magnets
MAX_MAGNET_URI_LEN = 4096     # cap on a single magnet URI length (bytes)
MAX_SCRAPE_BATCH_ID_LEN = 128

# KEEP IN SYNC with app/src-tauri/src/{settings,sidecar_manager}.rs and the
# frontend validators. The sidecar is a second settings boundary: startup
# handshake receives the JSON file before read_settings returns a clamped copy
# to the WebView, and pending retry later reads this state directly.
MIN_RD_CACHE_WAIT_SECS = 5
MAX_RD_CACHE_WAIT_SECS = 300
MAX_RD_MIN_SIZE_MB = 1_000_000

# KEEP IN SYNC with p115.py, app/src-tauri/src/{p115_store,settings,commands}.rs,
# and frontend validators.
P115_COOKIES_MAX_BYTES = p115.P115_COOKIES_MAX_BYTES
ALLOWED_P115_QR_APPS = p115.ALLOWED_P115_QR_APPS
DEFAULT_P115_QR_APP = p115.DEFAULT_P115_QR_APP
MAX_P115_WP_PATH_ID_LEN = p115.MAX_P115_WP_PATH_ID_LEN
MAX_REGISTER_ED2K = p115.MAX_REGISTER_ED2K
MAX_ED2K_URI_LEN = p115.MAX_ED2K_URI_LEN
MAX_ED2K_FILE_SIZE = p115.MAX_ED2K_FILE_SIZE
MAX_P115_BATCH_SIZE = p115.MAX_P115_BATCH_SIZE
P115_QR_POLL_DEADLINE_SECS = p115.P115_QR_POLL_DEADLINE_SECS
P115_API_DEADLINE_SECS = p115.P115_API_DEADLINE_SECS
P115_TASK_LIST_MIN_PAGE = p115.P115_TASK_LIST_MIN_PAGE
P115_TASK_LIST_MAX_PAGE = p115.P115_TASK_LIST_MAX_PAGE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_MAGNET_SCHEME = "magnet:"

# BTIH v1 is 40 hex chars; v2 is 64. The {1,128} bound keeps the regex
# linear (Sonar flags unbounded `+` on `[a-f0-9]` as polynomial
# backtracking) while still covering both.
_REDACT_MAGNET_RX = re.compile(
    r"^magnet:\?xt=urn:btih:([a-f0-9]{1,128})",
    re.IGNORECASE,
)


def redact_magnet(uri: str) -> str:
    """Keep `magnet:?xt=urn:btih:` + first 8 hex chars + `...`; drop the rest."""
    if not uri:
        return ""
    m = _REDACT_MAGNET_RX.match(uri)
    if m:
        return f"magnet:?xt=urn:btih:{m.group(1)[:8]}..."
    return f"{_MAGNET_SCHEME}..." if uri.lower().startswith(_MAGNET_SCHEME) else "<not-a-magnet>"


def _btih8(uri: str) -> str:
    """First 8 hex chars of the BTIH, lower-cased. `""` when unparseable.

    A join key for the outcome log that is deliberately NOT `redact_magnet()`
    output: that returns `magnet:?xt=urn:btih:<8hex>...`, and the release
    redaction gates (log-redaction-verification.md:23, m6a-release-smoke.md:53)
    grep the whole log directory for exactly `magnet:\\?xt|urn:btih` expecting
    zero hits. Bare hex carries the same joining power without tripping them.
    Same 8-char convention realdebrid._extract_magnet_hash already uses.
    """
    if not uri:
        return ""
    m = _REDACT_MAGNET_RX.match(uri)
    return m.group(1)[:8].lower() if m else ""


def _elapsed_ms(started: float) -> int:
    """Milliseconds since a `time.monotonic()` mark, floored at 0."""
    return max(0, int((time.monotonic() - started) * 1000))


def extract_magnet_dn(uri: str) -> str:
    """Extract and URL-decode the `dn=` parameter from a magnet URI.

    Magnet links typically include a display name (e.g.
    `dn=[javdb.com]SNOS-192`) which is the closest thing each magnet
    has to a per-row identifier. The frontend uses this as the row's
    `name` field so the "paste-magnet" path can render JAV codes in
    the result table and the "送至 RD 進度" 番號 column — without it,
    rows fall back to the synthetic group code "(直接貼上 N)".

    Returns `""` if no `dn=` is present. The value is URL-decoded
    (`+` -> space, `%XX` -> char) so multi-byte / spaced names display
    correctly. Not a secret: dn is the publicly-advertised name of the
    torrent, included in the magnet by the publisher.

    Parsing goes through stdlib `urllib.parse` instead of a regex over
    the raw URI so we never run an unbounded `[^&]+` capture (Sonar
    flags those as super-linear). `parse_qs` already handles `+` and
    `%XX` decoding for the value.
    """
    if not uri:
        return ""
    parsed = urllib.parse.urlparse(uri)
    values = urllib.parse.parse_qs(
        parsed.query, keep_blank_values=True
    ).get("dn")
    if not values:
        return ""
    return values[0]


def parse_cookie_string(s: str) -> dict[str, str]:
    """Parse `k=v; k=v` cookie header into dict. Empty/whitespace returns {}.

    Pairs containing CR or LF are dropped: a stray newline inside a
    cookie value is the classic shape for HTTP-header injection / response
    splitting (CWE-93). The desktop app never legitimately needs a
    multi-line cookie, so refusing is safer than escaping (F-05).
    """
    if not s or not s.strip():
        return {}
    out: dict[str, str] = {}
    for pair in s.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        if "\r" in pair or "\n" in pair:
            continue
        key, value = pair.split("=", 1)
        out[key.strip()] = value.strip()
    return out


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

class DaemonState:
    """In-memory state for a sidecar daemon process.

    Holds the handshake snapshot (cookies / token / settings / paths) and the
    MagnetHandleTable (UUID -> full magnet URI). Cleared on shutdown; never
    persisted to disk.
    """

    def __init__(self):
        self.handshake_done = False
        self.cookies: dict[str, str] = {}
        self.rd_token: str = ""
        self.settings: dict[str, Any] = {}
        self.paths: dict[str, str] = {}
        # Forward table: handle_id -> full magnet URI (original text, used
        # for clipboard write and RD HTTP body).
        self.magnets: dict[str, str] = {}
        # Reverse table: dedupe_key -> handle_id. The dedupe key is
        # `btih:<lowercase-hash>` when the magnet has a parseable
        # urn:btih:<hex>, otherwise the trimmed full string. This makes
        # two magnets with the same BTIH but different `dn=`, parameter
        # order, or hash case map to the SAME handle — without it, the
        # "send to RD" path could still double-bill for cosmetically
        # different but semantically identical magnets.
        self.magnet_to_handle: dict[str, str] = {}
        # handle_id -> the JavDB row as scraped (name/size/tags/date/code) plus
        # its rank inside the group it came from. Kept ONLY so the outcome log
        # can record what the row looked like at send time; nothing in the
        # protocol reads it back. Group ranks have to be computed here at fetch
        # time because only the rows the user actually sends reach the log —
        # the group can never be reconstructed afterwards.
        self.magnet_meta: dict[str, dict] = {}
        # Manual rows can share a BTIH/handle with a JavDB row. Keep their
        # sparse metadata separately so starting a new web batch can downgrade
        # a surviving manual-only handle after the old web groups disappear.
        self.manual_meta: dict[str, dict] = {}
        self.active_scrape_batch_id: str | None = None
        # Monotonic per-session counter so two fetches of the same JAV code
        # stay distinguishable in the log.
        self.fetch_seq = 0
        self.start_time = time.time()
        self.rd_session = None
        self.rd_pool = None
        self.rd_torrents_cache_lock = threading.Lock()
        self.rd_torrents_cache: Optional[dict[str, dict]] = None
        self.rd_torrents_cache_ts: float = 0.0
        self.rd_bad_torrent_ids: dict[str, float] = {}
        self.javdb_pool: Optional[JavDBSessionPool] = None
        # Sehuatang state (strictly isolated from JavDB/RD/115)
        self.sehuatang_cookies: dict[str, str] = {}
        self.sehuatang_pool: Optional[JavDBSessionPool] = None
        # 115 cloud offline state (strictly isolated from RD/magnets)
        self.p115_cookies: dict[str, str] = {}
        self.p115_session = None
        self.p115_sign_cache: dict[str, Any] = {}
        self.ed2k_links: dict[str, str] = {}
        self.ed2k_to_handle: dict[str, str] = {}
        self.lock = threading.RLock()


# ---------------------------------------------------------------------------
# Envelopes
# ---------------------------------------------------------------------------

def _ok(req: dict, extra: dict | None = None) -> dict:
    out = {"ok": True, "request_id": req.get("request_id")}
    if extra:
        out.update(extra)
    return out


def _err(req: dict, code: str, message: str, internal: str = "") -> dict:
    return {
        "ok": False,
        "request_id": req.get("request_id"),
        "error": {"code": code, "message": message, "internal": internal},
    }


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_hello(state: DaemonState, req: dict) -> dict:
    requested = req.get("protocol_version")
    if requested != PROTOCOL_VERSION:
        return _err(
            req,
            "protocol_mismatch",
            f"sidecar v{PROTOCOL_VERSION} vs requested v{requested}",
        )
    return _ok(req, {
        "protocol_version": PROTOCOL_VERSION,
        "sidecar_version": SIDECAR_VERSION,
        "engine": "curl_cffi",
    })


_HANDSHAKE_TOKEN_WARNING = {
    "code": "rd_token_format_invalid",
    # Generic message — never echoes the dirty value (M1). Covers both
    # the wrong-type case (e.g. hand-crafted handshake with rd_token=123)
    # and the wrong-shape case (e.g. dirty keyring blob with punctuation).
    "message": (
        "rd_token from handshake was not a well-formed Real-Debrid "
        "token (expected a string of <=255 ASCII alphanumeric chars); "
        "the value has been dropped and no token is configured"
    ),
}

_HANDSHAKE_P115_COOKIES_WARNING = {
    "code": "p115_cookies_invalid",
    # Generic message — never echoes the dirty cookie value.
    "message": (
        "p115_cookies from handshake was not well-formed "
        "(expected <=2048 bytes containing UID/CID/SEID/KID without CR/LF); "
        "the value has been dropped and 115 is not logged in"
    ),
}

_HANDSHAKE_SEHUATANG_COOKIES_WARNING = {
    "code": "sehuatang_cookies_invalid",
    "message": (
        "sehuatang_cookies from handshake was not well-formed; "
        "the value has been dropped"
    ),
}


def _parse_sehuatang_cookies(raw: Any) -> Optional[dict[str, str]]:
    """Validate and parse Sehuatang Cookie header string. Returns None if invalid."""
    if not isinstance(raw, str):
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return None
    if len(raw.encode("utf-8")) > SEHUATANG_COOKIES_MAX_BYTES:
        return None
    trimmed = raw.strip()
    if trimmed.lower().startswith("cookie:"):
        trimmed = trimmed[7:].strip()
    if not trimmed:
        return None
    parsed = {k: v for k, v in parse_cookie_string(trimmed).items() if k}
    if not parsed:
        return None
    return parsed


def cmd_handshake(state: DaemonState, req: dict) -> dict:
    cookies_raw = req.get("cookies")
    new_cookies = parse_cookie_string(cookies_raw) if isinstance(cookies_raw, str) else {}
    if state.cookies != new_cookies:
        _close_javdb_pool(state)
    state.cookies = new_cookies

    # Defensive ordering (F-04): `rd_token` MUST be validated before storing.
    # Passing a non-string or non-conforming token falls back to "" + warning.
    raw = req.get("rd_token")
    warnings: list[dict] = []
    if raw is None or raw == "":
        rd_token = ""
    elif isinstance(raw, str) and _is_valid_rd_token(raw):
        rd_token = raw
    else:
        # Machine-readable so a future UI/agent can prompt the user to
        # re-enter the token rather than silently seeing "rd_no_token".
        warnings.append(dict(_HANDSHAKE_TOKEN_WARNING))
        rd_token = ""
    if state.rd_token != rd_token:
        _close_rd_session(state)
    state.rd_token = rd_token

    raw_p115 = req.get("p115_cookies")
    if raw_p115 is None or raw_p115 == "":
        new_p115_cookies: dict[str, str] = {}
    elif isinstance(raw_p115, str):
        parsed_p115 = p115.parse_and_validate_p115_cookies(raw_p115)
        if parsed_p115 is not None:
            new_p115_cookies = parsed_p115[0]
        else:
            warnings.append(dict(_HANDSHAKE_P115_COOKIES_WARNING))
            new_p115_cookies = {}
    else:
        warnings.append(dict(_HANDSHAKE_P115_COOKIES_WARNING))
        new_p115_cookies = {}
    if state.p115_cookies != new_p115_cookies:
        _close_p115_session(state)
    state.p115_cookies = new_p115_cookies

    raw_sht = req.get("sehuatang_cookies")
    if raw_sht is None or (isinstance(raw_sht, str) and not raw_sht.strip()):
        new_sht_cookies: dict[str, str] = {}
    elif isinstance(raw_sht, str):
        parsed_sht = _parse_sehuatang_cookies(raw_sht)
        if parsed_sht is not None:
            new_sht_cookies = parsed_sht
        else:
            warnings.append(dict(_HANDSHAKE_SEHUATANG_COOKIES_WARNING))
            new_sht_cookies = {}
    else:
        warnings.append(dict(_HANDSHAKE_SEHUATANG_COOKIES_WARNING))
        new_sht_cookies = {}
    if state.sehuatang_cookies != new_sht_cookies:
        _close_sehuatang_pool(state)
    state.sehuatang_cookies = new_sht_cookies

    settings_raw = req.get("settings")
    state.settings = _normalize_runtime_settings(settings_raw)

    paths_raw = req.get("paths")
    state.paths = paths_raw if isinstance(paths_raw, dict) else {}

    state.handshake_done = True
    extra = {"warnings": warnings} if warnings else None
    return _ok(req, extra)


def cmd_ping(state: DaemonState, req: dict) -> dict:
    return _ok(req, {"uptime_seconds": int(time.time() - state.start_time)})


_BTIH_PREFIX = "urn:btih:"
_HEX_CHARS = frozenset("0123456789abcdef")


def _magnet_dedupe_key(full: str) -> str:
    """Identity key for magnet dedupe.

    Two magnet URIs that point at the same BitTorrent v1 content should
    hash to the same key even if they differ in:
      - `dn=` (display name) — JavDB sometimes serves different `dn`s
        for the same hash
      - parameter order — `magnet:?dn=...&xt=urn:btih:HASH` vs
        `magnet:?xt=urn:btih:HASH&dn=...`
      - tracker (`tr=`) list — different mirrors of the same content
      - hash case — some sources emit uppercase hex

    Strategy: parse the magnet URI with stdlib `urllib.parse` (avoids
    unbounded regex over the raw string, which Sonar flags as
    super-linear), find an `xt` value of the form `urn:btih:<hex>`,
    lowercase the hex and return `btih:<hex>`. If no BTIH can be
    parsed (e.g. v2 `urn:btmh:` or a malformed string that somehow
    slipped past upstream validation), fall back to `raw:` + trimmed full
    string so fallback key and btih key live in different namespaces and
    hostile non-btih inputs cannot forge collisions.
    """
    stripped = full.strip()
    parsed = urllib.parse.urlparse(stripped)
    for xt in urllib.parse.parse_qs(
        parsed.query, keep_blank_values=True
    ).get("xt", []):
        lower = xt.lower()
        if not lower.startswith(_BTIH_PREFIX):
            continue
        hash_hex = lower[len(_BTIH_PREFIX):]
        if hash_hex and all(c in _HEX_CHARS for c in hash_hex):
            return "btih:" + hash_hex
    return "raw:" + stripped if stripped else ""


def _intern_magnet(state: DaemonState, full: str) -> tuple[str, bool]:
    """Look up `full` in the reverse table (keyed by the normalized
    dedupe key, not the raw string); reuse the existing handle_id if
    found, otherwise allocate a new one. Returns `(handle_id, deduped)`.
    Updates BOTH the forward (`state.magnets`) and reverse
    (`state.magnet_to_handle`) maps so every caller sees the same
    identity.
    """
    key = _magnet_dedupe_key(full)
    existing = state.magnet_to_handle.get(key)
    if existing is not None:
        return existing, True
    handle_id = f"h-{uuid.uuid4()}"
    state.magnets[handle_id] = full
    state.magnet_to_handle[key] = handle_id
    return handle_id, False


_JAVDB_ALLOWED_HOST = "javdb.com"


def _is_javdb_host(host: str) -> bool:
    """True iff `host` is javdb.com or an immediate subdomain.

    requests.Session.get(url, cookies=dict) does NOT scope cookies by
    host — every cookie in the dict is appended to the outgoing
    `Cookie:` header no matter what URL `url` points at. Without a host
    allowlist, a user tricked into supplying an arbitrary HTTPS URL
    would leak `_jdb_session` + `cf_clearance` to the attacker's
    endpoint (F-01 / CWE-200 / CWE-540).

    Deliberately NOT widened to numeric mirrors (`javdb\\d*.com`): a review
    round proposed it, and it was rejected because there is no trustworthy
    official list of which numbered domains JavDB actually owns. Every extra
    host in this allowlist is another endpoint the session cookies get handed
    to, so the allowlist only grows on evidence, never on convenience.
    """
    if not host:
        return False
    host = host.lower()
    return host == _JAVDB_ALLOWED_HOST or host.endswith("." + _JAVDB_ALLOWED_HOST)


# Sort key for a missing upload date. Must sort AFTER every real ISO date:
# a raw "" compares as smaller than "2019-01-01", which would hand rank 1
# ("earliest upload") to every row JavDB left undated. Same sentinel and same
# reasoning as the frontend's rdPriority.rdDateKey.
_NO_DATE_SORT_KEY = "9999-99-99"


def _record_group_meta(
    state: DaemonState,
    code: str,
    rows: list[dict],
    batch_id: str | None = None,
    source: str = "javdb",
) -> None:
    """Remember each row's scraped fields + its rank inside this fetch.

    Ranks are 1-based: `date_rank` 1 = oldest upload, `size_rank` 1 = largest
    file. They are computed HERE rather than at analysis time because the log
    only ever sees the rows the user chose to send — "was this the oldest of
    the five?" is unanswerable once the other four are gone.

    Deliberately stores raw scraped values only. No prefix matching, no HD
    verdict: the heuristic's single source of truth is rdPriority.ts, and a
    frozen verdict would lock old log rows into whatever the rules were the
    day they were written.
    """
    # One handle is one sendable candidate. The frontend dedupes by handle and
    # keeps the first visible occurrence, so ranks and metadata must be based
    # on that same canonical row. Dict comprehensions over the raw rows used to
    # keep the LAST duplicate's rank while the loop below kept the FIRST row's
    # fields, producing impossible combinations such as "oldest row, rank 2".
    canonical_rows: list[dict] = []
    seen_handles: set[str] = set()
    for row in rows:
        hid = row["handle_id"]
        if hid in seen_handles:
            continue
        seen_handles.add(hid)
        canonical_rows.append(row)

    by_date = sorted(canonical_rows, key=lambda r: (r.get("date") or _NO_DATE_SORT_KEY))
    date_rank = {r["handle_id"]: i + 1 for i, r in enumerate(by_date)}
    by_size = sorted(
        canonical_rows,
        key=lambda r: parse_size_gb(r.get("size") or ""),
        reverse=True,
    )
    size_rank = {r["handle_id"]: i + 1 for i, r in enumerate(by_size)}

    for r in canonical_rows:
        hid = r["handle_id"]
        prev = state.magnet_meta.get(hid)
        # An earlier JavDB group in this visible scrape batch already claimed this handle
        # (same BTIH on two pages — a re-release or a compilation). Keep the
        # first claim: the frontend attributes the row first-occurrence-wins
        # with web groups at the array head (rowClassByHandle,
        # buildSelectedSendItems), so the code/tags/rank the user actually
        # acted on are the FIRST group's. Recording the second group's would
        # log a class the user never saw — and rank is unrecoverable once
        # overwritten. Manual metadata is the opposite case and must still be
        # upgraded: it only ever carries a `dn=`.
        if (prev is not None and prev.get("source") in ("javdb", "sehuatang")
                and prev.get("_batch_id") == batch_id):
            continue
        state.magnet_meta[hid] = {
            "code": code,
            "name": r.get("name", ""),
            "size": r.get("size", ""),
            "tags": list(r.get("tags", []) or []),
            "date": r.get("date", ""),
            "source": source,
            # Internal ownership marker only; rd_outcome_log copies an
            # explicit allowlist of public metadata fields and never emits it.
            "_batch_id": batch_id,
            "group_seq": state.fetch_seq,
            "group_size": len(canonical_rows),
            "date_rank": date_rank[hid],
            "size_rank": size_rank[hid],
        }


def _begin_scrape_meta_batch(state: DaemonState, batch_id: str | None) -> None:
    """Align metadata ownership with the frontend's replace-all web batch.

    startScrape forgets web-only handles but deliberately retains handles also
    shown by a manual row. If the new batch never returns that BTIH, no fetch
    can overwrite its old JavDB metadata; restore the separately-held manual
    metadata at the batch boundary so the outcome log matches the rows still
    visible. A repeated URL/retry in the same batch is a no-op.
    """
    if batch_id is None or batch_id == state.active_scrape_batch_id:
        return
    for hid in list(state.magnet_meta):
        meta = state.magnet_meta[hid]
        if meta.get("source") not in ("javdb", "sehuatang"):
            continue
        manual = state.manual_meta.get(hid)
        if manual is None:
            state.magnet_meta.pop(hid, None)
        else:
            state.magnet_meta[hid] = dict(manual)
    state.active_scrape_batch_id = batch_id


def _validate_batch_id(batch_id: Any) -> Optional[tuple[str, str]]:
    if not isinstance(batch_id, str) or not batch_id or len(batch_id) > MAX_SCRAPE_BATCH_ID_LEN:
        return ("bad_request", "batch_id must be a non-empty bounded string")
    return None


def _validate_javdb_url(url: Any) -> Optional[tuple[str, str]]:
    # Require https:// — JavDB itself serves over TLS, so accepting plain
    # http:// here would only enable MITM / Cloudflare-bypass attempts
    # against the user's cookies, never a legitimate fetch. Sonar's
    # "Using http protocol is insecure" (S5332) flags the previous
    # http-or-https accept-list as a clear-text-channel risk.
    if not isinstance(url, str) or not url.startswith("https://"):
        return ("bad_request", "url must start with https://")
    try:
        host = (urllib.parse.urlparse(url).hostname or "")
    except ValueError:
        return ("bad_request", "url is not a valid URL")
    # F-01: pin the host to javdb.com (or *.javdb.com). See
    # _is_javdb_host for the rationale; without this gate the JavDB
    # cookies would be sent to any HTTPS URL the caller passes in.
    if not _is_javdb_host(host):
        return ("bad_request", "url host not allowed")
    return None


def _process_scraped_magnets(state: DaemonState, magnets_in: list[dict]) -> list[dict]:
    """Bound, validate and intern magnets parsed from page."""
    if len(magnets_in) > MAX_FETCH_MAGNETS:
        magnets_in = magnets_in[:MAX_FETCH_MAGNETS]
    magnets_out = []
    for m in magnets_in:
        full = m.get("magnet", "")
        if not isinstance(full, str) or len(full) > MAX_MAGNET_URI_LEN:
            continue   # silently drop oversized — the page itself is malicious
        if not full.lower().startswith(_MAGNET_SCHEME):
            continue   # F-xx: hostile page may serve non-magnet hrefs
                       # the register path enforces the same prefix, so both writers
                       # into the handle table agree.
        # Intern via the reverse table so a magnet that already has a
        # handle (e.g. re-fetch of the same JavDB page, or previously
        # registered by the paste path) keeps its existing handle_id.
        handle_id, _deduped = _intern_magnet(state, full)
        magnets_out.append({
            "handle_id": handle_id,
            "name": m.get("name", ""),
            "size": m.get("size", ""),
            "tags": list(m.get("tags", [])),
            "date": m.get("date", ""),
            "magnet_redacted": redact_magnet(full),
        })
    return magnets_out


def cmd_fetch_javdb(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before fetch_javdb")
    url = req.get("url")
    batch_id = req.get("batch_id")
    batch_err = _validate_batch_id(batch_id)
    if batch_err is not None:
        return _err(req, batch_err[0], batch_err[1])
    assert isinstance(batch_id, str)

    with state.lock:
        # The frontend has already replaced its web groups by the time this RPC is
        # made. Reset ownership before URL validation as well as before network I/O:
        # an allowlist rejection is still a settled first row of the new batch.
        _begin_scrape_meta_batch(state, batch_id)
        cookies = dict(state.cookies)
        pool = state.javdb_pool

    url_err = _validate_javdb_url(url)
    if url_err is not None:
        return _err(req, url_err[0], url_err[1])
    assert isinstance(url, str)

    try:
        if pool is not None:
            session, engine, gen = pool.acquire()
            broken = False
            try:
                result = fetch_magnets(url, session, cookies)
                if "403" in (result.get("error", "") or ""):
                    # Evict Cloudflare-flagged TLS/HTTP2 session instead of
                    # returning it to the top of the LIFO pool.
                    broken = True
            except Exception:
                broken = True
                raise
            finally:
                pool.release(session, engine, gen, broken=broken)
        else:
            session, engine = create_session()
            try:
                result = fetch_magnets(url, session, cookies)
            finally:
                if hasattr(session, "close"):
                    session.close()
    except Exception as e:
        # Redact: never echo exception message; type only.
        return _err(req, "network", f"fetch failed: {type(e).__name__}")

    error = result.get("error", "") or ""
    if error:
        if "403" in error:
            return _err(req, "cloudflare_block",
                        "JavDB returned 403 / challenge")
        retry_after = result.get("retry_after")
        if (
            isinstance(retry_after, (int, float))
            and not isinstance(retry_after, bool)
            and math.isfinite(retry_after)
            and retry_after >= 0
        ):
            capped = round(min(float(retry_after), MAX_FETCH_RETRY_AFTER_SECONDS), 2)
            return _err(req, "network", f"{error} (Retry-After: {capped:g}s)")
        return _err(req, "network", error)

    with state.lock:
        magnets_out = _process_scraped_magnets(state, result.get("magnets", []) or [])
        state.fetch_seq += 1
        _record_group_meta(
            state,
            result.get("code", "") or "",
            magnets_out,
            batch_id=batch_id,
        )

    return _ok(req, {
        "result": {
            "engine": engine,
            "url": url,
            "code": result.get("code", "") or "",
            "title": result.get("title", "") or "",
            "magnet_count": len(magnets_out),
            "magnets": magnets_out,
        }
    })


def cmd_fetch_sehuatang(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before fetch_sehuatang")
    url = req.get("url")
    batch_id = req.get("batch_id")
    batch_err = _validate_batch_id(batch_id)
    if batch_err is not None:
        return _err(req, batch_err[0], batch_err[1])
    assert isinstance(batch_id, str)

    with state.lock:
        _begin_scrape_meta_batch(state, batch_id)
        cookies = dict(state.sehuatang_cookies)
        pool = state.sehuatang_pool

    url_err = sehuatang_scraper.validate_sehuatang_url(url)
    if url_err is not None:
        return _err(req, url_err[0], url_err[1])
    assert isinstance(url, str)

    try:
        if pool is not None:
            session, engine, gen = pool.acquire()
            broken = False
            try:
                result = sehuatang_scraper.fetch_sehuatang_magnets(url, session, cookies)
                if "403" in (result.get("error", "") or ""):
                    broken = True
            except Exception:
                broken = True
                raise
            finally:
                pool.release(session, engine, gen, broken=broken)
        else:
            session, engine = sehuatang_scraper.create_sehuatang_session()
            try:
                result = sehuatang_scraper.fetch_sehuatang_magnets(url, session, cookies)
            finally:
                if hasattr(session, "close"):
                    session.close()
    except Exception as e:
        return _err(req, "network", f"fetch failed: {type(e).__name__}")

    error = result.get("error", "") or ""
    if error:
        if "403" in error:
            return _err(
                req,
                "cloudflare_block",
                "Sehuatang returned 403 / verification gate — 請至設定更新色花堂 Cookies",
            )
        if "redirect" in error:
            return _err(
                req,
                "cloudflare_block",
                "Sehuatang returned 403 / redirect to verification — 請至設定更新色花堂 Cookies",
            )
        retry_after = result.get("retry_after")
        if (
            isinstance(retry_after, (int, float))
            and not isinstance(retry_after, bool)
            and math.isfinite(retry_after)
            and retry_after >= 0
        ):
            capped = round(min(float(retry_after), MAX_FETCH_RETRY_AFTER_SECONDS), 2)
            return _err(req, "network", f"{error} (Retry-After: {capped:g}s)")
        return _err(req, "network", error)

    with state.lock:
        magnets_out = _process_scraped_magnets(state, result.get("magnets", []) or [])
        state.fetch_seq += 1
        _record_group_meta(
            state,
            result.get("code", "") or "",
            magnets_out,
            batch_id=batch_id,
            source="sehuatang",
        )

    return _ok(req, {
        "result": {
            "engine": engine,
            "url": url,
            "code": result.get("code", "") or "",
            "title": result.get("title", "") or "",
            "magnet_count": len(magnets_out),
            "magnets": magnets_out,
        }
    })


def cmd_resolve_magnet(state: DaemonState, req: dict) -> dict:
    handle_id = req.get("handle_id")
    if not isinstance(handle_id, str):
        return _err(req, "bad_request", "handle_id must be a string")
    full = state.magnets.get(handle_id)
    if full is None:
        return _err(req, "unknown_handle",
                    "magnet handle not in current session")
    return _ok(req, {"magnet": full})


def cmd_resolve_magnets(state: DaemonState, req: dict) -> dict:
    handle_ids = req.get("handle_ids")
    if not isinstance(handle_ids, list):
        return _err(req, "bad_request", "handle_ids must be a list")
    found = []
    unknown = []
    for hid in handle_ids:
        if not isinstance(hid, str):
            unknown.append(str(hid))
            continue
        full = state.magnets.get(hid)
        if full is None:
            unknown.append(hid)
        else:
            found.append({"handle_id": hid, "magnet": full})
    return _ok(req, {"magnets": found, "unknown": unknown})


def cmd_forget_magnets(state: DaemonState, req: dict) -> dict:
    if "handle_ids" not in req or req.get("handle_ids") is None:
        n = len(state.magnets)
        state.magnets.clear()
        state.magnet_to_handle.clear()
        state.magnet_meta.clear()
        state.manual_meta.clear()
        state.active_scrape_batch_id = None
        return _ok(req, {"forgot": n})

    handle_ids = req.get("handle_ids")
    if not isinstance(handle_ids, list):
        return _err(req, "bad_request", "handle_ids must be a list of strings")

    if not all(isinstance(hid, str) for hid in handle_ids):
        return _err(req, "bad_request", "handle_ids must be a list of strings")

    seen = set()
    forgot = 0
    for hid in handle_ids:
        if hid in seen:
            continue
        seen.add(hid)
        if hid in state.magnets:
            magnet_uri = state.magnets.pop(hid)
            key = _magnet_dedupe_key(magnet_uri)
            if state.magnet_to_handle.get(key) == hid:
                del state.magnet_to_handle[key]
            state.magnet_meta.pop(hid, None)
            state.manual_meta.pop(hid, None)
            forgot += 1
    return _ok(req, {"forgot": forgot})


def cmd_register_magnets(state: DaemonState, req: dict) -> dict:
    """Register raw magnet URIs into the handle table without going through
    a JavDB fetch. Used by the "paste magnet → send to RD" UI path.

    Each input must start with `magnet:`; non-magnets are returned in
    `invalid` so the frontend can flag them. Deduplication is performed
    via the reverse table (`state.magnet_to_handle`) so a magnet that
    already has a handle — whether from a previous register call OR a
    previous fetch_javdb — keeps that handle and is flagged
    `deduped: true`. This is what prevents the "send N to RD" path
    from double-billing the same magnet across groups.
    """
    magnets_in = req.get("magnets")
    if not isinstance(magnets_in, list):
        return _err(req, "bad_request", "magnets must be a list of strings")
    if len(magnets_in) > MAX_REGISTER_MAGNETS:
        return _err(req, "bad_request",
                    f"too many magnets (max {MAX_REGISTER_MAGNETS})")

    registered: list[dict] = []
    invalid: list[str] = []

    for raw in magnets_in:
        if not isinstance(raw, str):
            invalid.append(str(raw)[:64])
            continue
        s = raw.strip()
        if len(s) > MAX_MAGNET_URI_LEN:
            invalid.append(s[:64])   # truncate for invalid list so we don't echo full
            continue
        if not s.lower().startswith(_MAGNET_SCHEME):
            invalid.append(s[:64])
            continue

        handle_id, deduped = _intern_magnet(state, s)
        dn = extract_magnet_dn(s)
        # Keep a separate sparse backup even when JavDB metadata currently wins.
        # A later scrape replaces all web groups but retains shared manual
        # handles; if the new web batch omits this BTIH, the backup becomes the
        # truthful metadata for the still-visible manual row.
        manual_meta = {
            "code": "",
            "name": dn,
            "size": "",
            "tags": [],
            "date": "",
            "source": "manual",
            "group_seq": None,
            "group_size": None,
            "date_rank": None,
            "size_rank": None,
        }
        # First manual occurrence wins, matching the frontend's stable group
        # order when the same handle is pasted again.
        state.manual_meta.setdefault(handle_id, manual_meta)
        if handle_id not in state.magnet_meta:
            state.magnet_meta[handle_id] = dict(state.manual_meta[handle_id])
        registered.append({
            "handle_id": handle_id,
            "magnet_redacted": redact_magnet(s),
            "name": dn,
            "deduped": deduped,
        })

    return _ok(req, {"registered": registered, "invalid": invalid})


def cmd_update_settings(state: DaemonState, req: dict) -> dict:
    new_settings = req.get("settings")
    if new_settings is not None and not isinstance(new_settings, dict):
        return _err(req, "bad_request", "settings must be a dict when provided")
    if new_settings is not None:
        state.settings = _normalize_runtime_settings(new_settings)
    return _ok(req)


def cmd_set_cookies(state: DaemonState, req: dict) -> dict:
    """Update state.cookies at runtime so a cf_clearance refresh doesn't
    require an app restart.

    Mirrors ``cmd_rd_set_token``:
      - handshake gate (F-17): refuse until handshake is established.
      - ``cookies`` may be ``null`` / ``""`` to clear, or a non-empty
        ``Cookie:``-header-style string (``k=v; k=v``) to set.
      - parsing reuses ``parse_cookie_string`` (already drops CR/LF
        pairs per F-05).

    The full cookies blob is opaque text — we don't size-validate here
    beyond what ``parse_cookie_string`` already enforces because the
    Rust caller (``save_cookies`` / ``migrate_cookies_now``) applies
    the [`cookie_store::COOKIES_MAX_BYTES`] cap before crossing IPC.
    """
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before set_cookies")
    cookies = req.get("cookies")
    if cookies is None:
        _close_javdb_pool(state)
        state.cookies = {}
        return _ok(req, {"set": False})
    if not isinstance(cookies, str):
        return _err(req, "bad_request", "cookies must be a string when provided")
    if not cookies.strip():
        _close_javdb_pool(state)
        state.cookies = {}
        return _ok(req, {"set": False})
    new_cookies = parse_cookie_string(cookies)
    if state.cookies != new_cookies:
        _close_javdb_pool(state)
    state.cookies = new_cookies
    return _ok(req, {"set": bool(state.cookies)})


def cmd_sehuatang_set_cookies(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before sehuatang_set_cookies")
    cookies = req.get("cookies")
    if cookies is None:
        _close_sehuatang_pool(state)
        state.sehuatang_cookies = {}
        return _ok(req, {"set": False})
    if not isinstance(cookies, str):
        return _err(req, "bad_request", "cookies must be a string when provided")
    if not cookies.strip():
        _close_sehuatang_pool(state)
        state.sehuatang_cookies = {}
        return _ok(req, {"set": False})
    new_cookies = _parse_sehuatang_cookies(cookies)
    if new_cookies is None:
        return _err(req, "sehuatang_cookies_invalid", "sehuatang_cookies_invalid")
    if state.sehuatang_cookies != new_cookies:
        _close_sehuatang_pool(state)
    state.sehuatang_cookies = new_cookies
    return _ok(req, {"set": True})


def cmd_cancel(state: DaemonState, req: dict) -> dict:
    # `run_daemon` drains in-flight concurrent fetches before dispatching
    # barrier commands like `cancel`. Acknowledge so the Rust caller's
    # protocol-level cancel path succeeds without error.
    return _ok(req)


# ---------------------------------------------------------------------------
# M5: Real-Debrid commands
#
# Design notes:
# - Per-magnet (singular) request/response. The Rust caller drives the batch
#   loop, which lets us emit progress events between items and stop early
#   on cancel without protocol-level streaming.
# - Sidecar is the only place RD HTTP traffic happens; the Rust layer never
#   sees the RD token in flight (only on rd_set_token).
# - Pending state lives in Rust; sidecar does NOT persist torrent ids to disk.
# - Errors are mapped to stable codes so the frontend can localize messages
#   without regex-matching English strings.
# ---------------------------------------------------------------------------

_RD_ERR_AUTH = "rd_token_invalid"
_RD_ERR_PREMIUM = "rd_premium_required"
_RD_ERR_RATE = "rd_rate_limited"
_RD_ERR_API = "rd_api_error"
_RD_ERR_NO_TOKEN = "rd_no_token"
_RD_ERR_MAGNET = "rd_magnet_error"
_RD_ERR_DOWNLOAD = "rd_download_failed"
_RD_ERR_SELECT_FILES = "rd_select_files_failed"
_RD_ERR_INTERNAL = "rd_internal"

_RD_NO_TOKEN_MSG = "RD token not configured"
_RD_TORRENTS_CACHE_TTL_SECS = 15.0
_RD_BAD_TORRENT_TTL_SECS = 600.0
_RD_BAD_TORRENT_MAX_SIZE = 512


def _active_bad_torrent_ids_locked(state: DaemonState, now: float) -> set[str]:
    """清理過期項並回傳目前有效之壞 torrent_id 集合（呼叫端須持有 rd_torrents_cache_lock）。"""
    bad_map = getattr(state, "rd_bad_torrent_ids", None)
    if not isinstance(bad_map, dict) or not bad_map:
        return set()
    expired = [tid for tid, exp in bad_map.items() if exp <= now]
    for tid in expired:
        bad_map.pop(tid, None)
    return set(bad_map.keys())


def _mark_rd_torrent_bad(
    state: DaemonState,
    torrent_id: str,
    btih: Optional[str] = None,
) -> None:
    """將選檔失敗的 torrent_id 加入記憶體黑名單，並從短 TTL 快取剔除對應壞項目。"""
    if not isinstance(torrent_id, str) or not torrent_id:
        return

    def _apply() -> None:
        bad_map = getattr(state, "rd_bad_torrent_ids", None)
        if not isinstance(bad_map, dict):
            bad_map = {}
            state.rd_bad_torrent_ids = bad_map
        now = time.monotonic()
        expired = [tid for tid, exp in bad_map.items() if exp <= now]
        for tid in expired:
            bad_map.pop(tid, None)
        bad_map[torrent_id] = now + _RD_BAD_TORRENT_TTL_SECS
        while len(bad_map) > _RD_BAD_TORRENT_MAX_SIZE:
            oldest_tid = min(bad_map, key=bad_map.get)
            bad_map.pop(oldest_tid, None)
        cache = getattr(state, "rd_torrents_cache", None)
        if isinstance(cache, dict):
            btih_key = btih.lower() if isinstance(btih, str) and btih else None
            stale_keys = [
                k for k, v in cache.items()
                if (isinstance(v, dict) and v.get("id") == torrent_id)
                or (
                    btih_key is not None
                    and k == btih_key
                    and (not isinstance(v, dict) or v.get("id") in (None, "", torrent_id))
                )
            ]
            for k in stale_keys:
                cache.pop(k, None)

    cache_lock = getattr(state, "rd_torrents_cache_lock", None)
    if cache_lock is not None:
        with cache_lock:
            _apply()
    else:
        _apply()


def _accepts_kwarg(fn: Any, name: str) -> bool:
    """透過 inspect.signature 檢查可呼叫物件是否接受指定關鍵字參數或 **kwargs。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _index_reusable_torrents(
    items: list[dict],
    exclude_ids: Optional[set[str]] = None,
) -> dict[str, dict]:
    """依 hash.lower() 建立可複用 RD torrent 查詢表；同 hash 優先保留 downloaded。"""
    from realdebrid import _REUSABLE_RD_STATUSES

    indexed: dict[str, dict] = {}
    if not isinstance(items, list):
        return indexed
    for item in items:
        if not isinstance(item, dict):
            continue
        h = item.get("hash")
        tid = item.get("id")
        status = item.get("status", "")
        if (
            not isinstance(h, str)
            or not h
            or not isinstance(tid, str)
            or not tid
            or status not in _REUSABLE_RD_STATUSES
            or (exclude_ids and tid in exclude_ids)
        ):
            continue
        key = h.lower()
        prev = indexed.get(key)
        if prev is None or (prev.get("status") != "downloaded" and status == "downloaded"):
            indexed[key] = item
    return indexed


def _get_rd_existing_torrents(state: DaemonState, client: Any) -> dict[str, dict]:
    """Single-flight + 短 TTL 快取查詢 RD 既有 torrents；失敗時 fail-open 回 {}。"""
    list_fn = getattr(client, "list_torrents", None)
    if not callable(list_fn):
        return {}
    with state.rd_torrents_cache_lock:
        now = time.monotonic()
        bad_ids = _active_bad_torrent_ids_locked(state, now)
        if (
            state.rd_torrents_cache is not None
            and (now - state.rd_torrents_cache_ts) < _RD_TORRENTS_CACHE_TTL_SECS
        ):
            if not bad_ids:
                return dict(state.rd_torrents_cache)
            return {
                k: v for k, v in state.rd_torrents_cache.items()
                if not (isinstance(v, dict) and v.get("id") in bad_ids)
            }
        try:
            items = list_fn(limit=250)
        except Exception as exc:
            logger.warning("RD list_torrents 查詢失敗（fail-open）: %s", type(exc).__name__)
            return {}
        bad_ids = _active_bad_torrent_ids_locked(state, time.monotonic())
        indexed = _index_reusable_torrents(items, exclude_ids=bad_ids)
        state.rd_torrents_cache = indexed
        state.rd_torrents_cache_ts = time.monotonic()
        return dict(indexed)


def _update_rd_torrents_cache(state: DaemonState, magnet: str, result: dict) -> None:
    """送出成功後回寫短 TTL 快取，讓同批內重複送出同一 magnet 可直接命中。"""
    from realdebrid import RealDebrid, _REUSABLE_RD_STATUSES

    btih = RealDebrid.extract_btih_hex(magnet)
    tid = result.get("torrent_id", "")
    if not btih or not isinstance(tid, str) or not tid:
        return
    res_status = result.get("status")
    cached_status = "downloaded" if res_status == "completed" else result.get("rd_status", "")
    if cached_status not in _REUSABLE_RD_STATUSES:
        return
    with state.rd_torrents_cache_lock:
        if state.rd_torrents_cache is not None:
            prev = state.rd_torrents_cache.get(btih)
            if prev is None or prev.get("status") != "downloaded" or cached_status == "downloaded":
                state.rd_torrents_cache[btih] = {
                    "id": tid,
                    "hash": btih,
                    "status": cached_status,
                }


def _classify_rd_error(message: str) -> str:
    """Bucket a RealDebridError message into a stable error code."""
    m = (message or "").lower()
    if "magnet_error" in m or "磁力解析失敗" in m or "磁力錯誤" in m:
        return _RD_ERR_MAGNET
    if "下載失敗" in m or "download failed" in m:
        return _RD_ERR_DOWNLOAD
    if m.startswith("http 401:") or "token 無效" in m or ("token" in m and "過期" in m):
        return _RD_ERR_AUTH
    if m.startswith("http 403:") or "premium" in m or "權限不足" in m:
        return _RD_ERR_PREMIUM
    if m.startswith("http 429:") or ("rate" in m and "limit" in m) or "頻率過高" in m:
        return _RD_ERR_RATE
    if "rd 選檔失敗" in m:
        return _RD_ERR_SELECT_FILES
    return _RD_ERR_API


def _rd_settings(state: DaemonState) -> dict:
    """Nested `rd` settings, guaranteed dict.

    `settings` itself is type-guarded at the handshake/update_settings
    boundary, but the nested `rd` key is not — a truthy non-dict (string,
    list) would otherwise reach `.get()` and turn every RD command into an
    opaque `internal` envelope until settings are replaced.
    """
    settings = state.settings
    if not isinstance(settings, dict):
        return {}
    rd = settings.get("rd")
    return rd if isinstance(rd, dict) else {}


def _parse_decimal_int(value) -> int | None:
    """Parse a JSON integer/string without letting malformed text escape.

    `str.isdigit()` is not an int() safety check: Unicode superscripts return
    true but cannot be parsed, and stripping '-' accepts strings like '--5'.
    """
    if type(value) is int:
        return value
    if not isinstance(value, str) or not value:
        return None
    digits = value[1:] if value.startswith("-") else value
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    try:
        return int(value, 10)
    except ValueError:
        return None


def _normalize_runtime_settings(settings) -> dict:
    """Copy settings and clamp persisted RD / 115 fields at the sidecar boundary.

    This function protects both writers of state.settings (handshake and
    update_settings). Request-local overrides have their own parsing path;
    cache_wait is bounded there, while min_size_mb is intentionally forwarded
    as a non-negative integer and remains capped here for persisted settings.
    """
    if not isinstance(settings, dict):
        return {}
    normalized = dict(settings)
    rd_raw = settings.get("rd")
    if isinstance(rd_raw, dict):
        rd = dict(rd_raw)
        bounds = {
            "cache_wait_seconds": (MIN_RD_CACHE_WAIT_SECS, MAX_RD_CACHE_WAIT_SECS),
            "min_size_mb": (0, MAX_RD_MIN_SIZE_MB),
        }
        for key, (floor, ceiling) in bounds.items():
            if key not in rd:
                continue
            # Parse any signed integer first, then clamp. Using `floor` as
            # the parser minimum would discard cache_wait=1 and fall back to 15,
            # whereas Rust's persisted-settings contract deliberately maps it to
            # the nearest valid value (5).
            value = _parse_decimal_int(rd.get(key))
            if value is None:
                rd.pop(key, None)
            else:
                rd[key] = max(floor, min(value, ceiling))
        normalized["rd"] = rd

    p115_raw = settings.get("p115")
    if isinstance(p115_raw, dict):
        p115_cfg = dict(p115_raw)
        qr_app = p115_cfg.get("qr_app")
        if not isinstance(qr_app, str) or qr_app not in ALLOWED_P115_QR_APPS:
            p115_cfg["qr_app"] = DEFAULT_P115_QR_APP
        wp_path_id = p115_cfg.get("wp_path_id")
        if not isinstance(wp_path_id, str) or not p115.is_valid_wp_path_id(wp_path_id):
            p115_cfg["wp_path_id"] = ""
        normalized["p115"] = p115_cfg

    return normalized


_RD_RATE_LIMITER = None
_RD_LIMITER_LOCK = threading.Lock()


def _get_rd_rate_limiter():
    """Return the process-wide RD rate limiter, or None only when JAVDB_TEST_RD_API_BASE is a valid loopback override (same predicate as realdebrid._resolve_rd_api_base)."""
    override = os.environ.get("JAVDB_TEST_RD_API_BASE", "").strip()
    if override:
        try:
            from realdebrid import _is_loopback_http_url
        except ImportError:
            return None
        if _is_loopback_http_url(override):
            return None
    global _RD_RATE_LIMITER
    if _RD_RATE_LIMITER is None:
        with _RD_LIMITER_LOCK:
            if _RD_RATE_LIMITER is None:
                try:
                    from realdebrid import _RdRateLimiter
                    _RD_RATE_LIMITER = _RdRateLimiter()
                except ImportError:
                    return None
    return _RD_RATE_LIMITER


def _rd_client(state: DaemonState, token_override: str | None = None,
               min_size_mb: int | None = None, deadline: float | None = None,
               session=None):
    """Build a RealDebrid client reusing a pooled or shared session.

    `token_override` lets `rd_user` validate a candidate token without
    mutating state.rd_token until the user confirms.
    """
    from realdebrid import RealDebrid, RealDebridError  # local import: heavy
    token = token_override if token_override is not None else state.rd_token
    if not token:
        raise RealDebridError("RD_API_TOKEN not configured")
    if min_size_mb is None:
        rd_settings = _rd_settings(state)
        min_size_mb = _coerce_int_setting(
            rd_settings.get("min_size_mb"),
            min_value=0,
        )
        if min_size_mb is None:
            min_size_mb = 500

    if session is None and token_override is None and state.rd_token:
        if getattr(state, "rd_session", None) is None:
            import requests
            state.rd_session = requests.Session()
        session = state.rd_session

    rate_limiter = _get_rd_rate_limiter()
    kwargs: dict[str, Any] = {"min_size_mb": min_size_mb}
    if deadline is not None:
        kwargs["deadline"] = deadline
    if rate_limiter is not None:
        kwargs["rate_limiter"] = rate_limiter
    if session is not None:
        kwargs["session"] = session
    try:
        client = RealDebrid(token, **kwargs)
    except TypeError:
        kwargs.pop("rate_limiter", None)
        kwargs.pop("session", None)
        client = RealDebrid(token, **kwargs)
        if session is not None and hasattr(client, "session"):
            client.session = session
            client.session.headers["Authorization"] = f"Bearer {token}"
            client._shared_session = True
    return client


def _resolve_strategy(state: DaemonState, override: str | None) -> str:
    if isinstance(override, str) and override:
        return override
    rd_settings = _rd_settings(state)
    s = rd_settings.get("file_pick")
    return s if isinstance(s, str) and s else "smart"


def _coerce_int_setting(value, *, min_value: int) -> int | None:
    parsed = _parse_decimal_int(value)
    return parsed if parsed is not None and parsed >= min_value else None


def _resolve_int_setting(
    state: DaemonState,
    key: str,
    override,
    default: int,
    *,
    min_value: int = 1,
) -> int:
    result = _coerce_int_setting(override, min_value=min_value)
    if result is not None:
        return result
    rd_settings = _rd_settings(state)
    result = _coerce_int_setting(rd_settings.get(key), min_value=min_value)
    if result is not None:
        return result
    return default


def cmd_rd_user(state: DaemonState, req: dict) -> dict:
    """Validate token + return account snapshot. Token override allowed
    so the settings UI can probe a candidate token before saving.

    A malformed override is rejected with `rd_token_format_invalid` before
    any HTTP call: an invalid header value would otherwise surface as an
    opaque internal error instead of a format message."""
    from realdebrid import RealDebridError, RealDebridSessionPool

    token_override = req.get("token")
    if token_override is not None and not isinstance(token_override, str):
        if not state.handshake_done:
            return _err(req, "bad_request", "handshake required before rd_user")
        return _err(req, "bad_request", "token must be a string when provided")
    if token_override and not _is_valid_rd_token(token_override):
        if not state.handshake_done:
            return _err(req, "bad_request", "handshake required before rd_user")
        return _err(req, "rd_token_format_invalid", "rd_token_format_invalid")

    with state.lock:
        if not state.handshake_done:
            return _err(req, "bad_request", "handshake required before rd_user")
        if not token_override and not state.rd_token:
            return _err(req, _RD_ERR_NO_TOKEN, _RD_NO_TOKEN_MSG)
        effective_token = token_override if token_override else state.rd_token
        rd_settings = _rd_settings(state)
        min_size_mb = _coerce_int_setting(rd_settings.get("min_size_mb"), min_value=0)
        if min_size_mb is None:
            min_size_mb = 500
        if not token_override and getattr(state, "rd_session", None) is None:
            if getattr(state, "rd_pool", None) is None:
                state.rd_pool = RealDebridSessionPool(max_size=16)
            pool = state.rd_pool
        else:
            pool = None

    pooled_session = None
    pooled_gen = 0
    broken = False
    try:
        deadline = time.monotonic() + 50.0
        if pool is not None:
            pooled_session, pooled_gen = pool.acquire()
        try:
            client = _rd_client(
                state,
                token_override=effective_token,
                min_size_mb=min_size_mb,
                deadline=deadline,
                session=pooled_session,
            )
        except TypeError:
            client = _rd_client(
                state,
                token_override=token_override or None,
                deadline=deadline,
            )
        try:
            info = client.user()
        finally:
            client.close()
    except RealDebridError as e:
        broken = True
        return _err(req, _classify_rd_error(str(e)), str(e))
    except Exception as e:
        broken = True
        return _err(req, _RD_ERR_INTERNAL, f"{type(e).__name__}: <redacted>")
    finally:
        if pool is not None and pooled_session is not None:
            pool.release(pooled_session, pooled_gen, broken=broken)
    return _ok(req, {
        "user": {
            "username": info.get("username", ""),
            "type": info.get("type", ""),
            "expiration": info.get("expiration", ""),
            "points": info.get("points", 0),
        }
    })


# !!! KEEP IN SYNC with the Rust `secret_store::RD_TOKEN_MAX_LEN`
# (`app/src-tauri/src/secret_store.rs`). Same rule applied on both
# sides of the IPC.
_RD_TOKEN_MAX_LEN = 255


def _is_valid_rd_token(token: str) -> bool:
    """Real-Debrid API tokens are 52 ASCII alphanumeric characters at
    time of writing. Bound to <=255 chars / ASCII-alnum so a paste of
    surrounding HTML, a stray newline, or a stale OAuth blob can't be
    stored as a token (F-04).

    !!! KEEP IN SYNC with the Rust ``secret_store::is_valid_rd_token``
    (``app/src-tauri/src/secret_store.rs``). The two implementations
    MUST accept and reject exactly the same strings — handshake
    (Python) and credential store (Rust) both gate on this rule, and
    drift would let a token pass one side but fail the other (silent
    UX breakage where the keyring holds a value the sidecar then drops
    at handshake time, or vice versa). If you change the rule, update
    both files in the same commit and re-run both test suites.
    """
    return (
        0 < len(token) <= _RD_TOKEN_MAX_LEN
        and all(c.isascii() and c.isalnum() for c in token)
    )


def cmd_rd_set_token(state: DaemonState, req: dict) -> dict:
    """Update state.rd_token at runtime. Used by the settings UI after the
    user pastes / changes a token, so a sidecar restart isn't needed."""
    # F-17: align with cmd_rd_send_magnet — require handshake first so a
    # caller cannot push tokens before the protocol is established.
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before rd_set_token")
    token = req.get("token")
    if token is None:
        _close_rd_session(state)
        state.rd_token = ""
        return _ok(req, {"set": False})
    if not isinstance(token, str):
        return _err(req, "bad_request", "token must be a string")
    if token == "":
        # Treat an explicit empty string like null — a clear, not a set.
        _close_rd_session(state)
        state.rd_token = ""
        return _ok(req, {"set": False})
    if not _is_valid_rd_token(token):
        return _err(req, "bad_request", "rd_token_format_invalid")
    # Tear down the pooled session whenever the token changes so neither its
    # Authorization header nor keep-alive sockets outlive the old credential.
    # _close_rd_session also runs on the clear paths above.
    if state.rd_token != token:
        _close_rd_session(state)
    state.rd_token = token
    return _ok(req, {"set": True})


def cmd_rd_send_magnet(state: DaemonState, req: dict) -> dict:
    """Add one magnet to RD, select files, wait `cache_wait` seconds.

    Returns one of:
      status="completed" with `links` (cached or quick cache hit)
      status="pending"   with `torrent_id`+`progress`+`rd_status`
                         (caller persists torrent_id on its side)
      ok=false           on non-recoverable error (token, bad magnet, etc.)
    """
    from realdebrid import RealDebrid, RealDebridError, RealDebridSessionPool

    handle_id = req.get("handle_id")
    if not isinstance(handle_id, str):
        if not state.handshake_done:
            return _err(req, "bad_request", "handshake required before rd_send_magnet")
        if not state.rd_token:
            return _err(req, _RD_ERR_NO_TOKEN, _RD_NO_TOKEN_MSG)
        return _err(req, "bad_request", "handle_id must be a string")

    with state.lock:
        if not state.handshake_done:
            return _err(req, "bad_request", "handshake required before rd_send_magnet")
        if not state.rd_token:
            return _err(req, _RD_ERR_NO_TOKEN, _RD_NO_TOKEN_MSG)
        rd_token = state.rd_token
        magnet = state.magnets.get(handle_id)
        if magnet is None:
            return _err(req, "unknown_handle", "magnet handle not in current session")

        strategy = _resolve_strategy(state, req.get("strategy"))
        req_cw_raw = req.get("cache_wait")
        req_has_cw = type(req_cw_raw) is int and req_cw_raw >= 1
        resolved_cw = _resolve_int_setting(
            state, "cache_wait_seconds", req.get("cache_wait"), 15, min_value=1,
        )
        cache_wait = resolved_cw if req_has_cw else min(resolved_cw, 15)
        min_size_mb = _resolve_int_setting(
            state, "min_size_mb", req.get("min_size_mb"), 500, min_value=0,
        )
        meta = state.magnet_meta.get(handle_id)
        if getattr(state, "rd_session", None) is None:
            if getattr(state, "rd_pool", None) is None:
                state.rd_pool = RealDebridSessionPool(max_size=16)
            pool = state.rd_pool
        else:
            pool = None

    started = time.monotonic()
    trail: list[str] = []
    log_ctx = {
        "btih8": _btih8(magnet),
        "meta": meta,
        "cache_wait": cache_wait,
        "file_pick": strategy,
        "min_size_mb": min_size_mb,
    }

    pooled_session = None
    pooled_gen = 0
    broken = False
    try:
        deadline = time.monotonic() + cache_wait + 75.0
        if pool is not None:
            pooled_session, pooled_gen = pool.acquire()
        try:
            client = _rd_client(
                state,
                token_override=rd_token,
                min_size_mb=min_size_mb,
                deadline=deadline,
                session=pooled_session,
            )
        except TypeError:
            client = _rd_client(state, min_size_mb=min_size_mb, deadline=deadline)
        try:
            existing_torrents = _get_rd_existing_torrents(state, client)
            if _accepts_kwarg(client.process_magnet, "on_bad_torrent"):
                btih = RealDebrid.extract_btih_hex(magnet)
                extra_kwargs: dict[str, Any] = {
                    "on_bad_torrent": lambda tid: _mark_rd_torrent_bad(state, tid, btih=btih),
                }
                if _accepts_kwarg(client.process_magnet, "existing_torrents"):
                    extra_kwargs["existing_torrents"] = existing_torrents
                # 不包裹 except TypeError，避免 process_magnet 內部 TypeError 被誤判為簽名不符而重跑
                result = client.process_magnet(
                    magnet, strategy=strategy, cache_wait=cache_wait,
                    observer=trail.append,
                    **extra_kwargs,
                )
            else:
                try:
                    result = client.process_magnet(
                        magnet, strategy=strategy, cache_wait=cache_wait,
                        observer=trail.append,
                        existing_torrents=existing_torrents,
                    )
                except TypeError:
                    result = client.process_magnet(
                        magnet, strategy=strategy, cache_wait=cache_wait,
                        observer=trail.append,
                    )
        finally:
            client.close()
    except RealDebridError as e:
        broken = True
        code = _classify_rd_error(str(e))
        # Failures are observations too: a magnet that RD refuses outright is a
        # different phenomenon from one that merely queues, and dropping the
        # error rows would bias the hit-rate tables upward.
        rd_outcome_log.log_send(
            outcome="error", elapsed_ms=_elapsed_ms(started), status_trail=trail,
            rd_status=trail[-1] if trail else "", error_code=code, **log_ctx,
        )
        return _err(req, code, str(e))
    except Exception as e:
        broken = True
        rd_outcome_log.log_send(
            outcome="error", elapsed_ms=_elapsed_ms(started), status_trail=trail,
            rd_status=trail[-1] if trail else "", error_code=_RD_ERR_INTERNAL, **log_ctx,
        )
        return _err(req, _RD_ERR_INTERNAL, f"{type(e).__name__}: <redacted>")
    finally:
        if pool is not None and pooled_session is not None:
            pool.release(pooled_session, pooled_gen, broken=broken)

    _update_rd_torrents_cache(state, magnet, result)

    status = result.get("status")
    if status == "completed":
        links = result.get("links", [])
        rd_outcome_log.log_send(
            outcome="completed", elapsed_ms=_elapsed_ms(started), status_trail=trail,
            torrent_id=result.get("torrent_id", ""),
            # process_magnet's completed dict carries no status field; the last
            # thing the poll loop saw is what got us here.
            rd_status=trail[-1] if trail else "",
            files_selected=True, link_count=len(links), **log_ctx,
        )
        return _ok(req, {
            "status": "completed",
            "torrent_id": result.get("torrent_id", ""),
            "name": result.get("name", ""),
            "links": links,
        })
    # pending
    rd_outcome_log.log_send(
        outcome="pending", elapsed_ms=_elapsed_ms(started), status_trail=trail,
        torrent_id=result.get("torrent_id", ""),
        rd_status=result.get("rd_status", ""),
        progress=result.get("progress", 0),
        files_selected=bool(result.get("files_selected", False)),
        **log_ctx,
    )
    return _ok(req, {
        "status": "pending",
        "torrent_id": result.get("torrent_id", ""),
        "name": result.get("name", ""),
        "rd_status": result.get("rd_status", ""),
        "progress": result.get("progress", 0),
        "files_selected": bool(result.get("files_selected", False)),
        "strategy": strategy,
    })


def cmd_rd_check_pending(state: DaemonState, req: dict) -> dict:
    """Re-check a previously-pending torrent_id. No magnet is required:
    caller-side pending records DO NOT store the magnet (per security model).
    """
    from realdebrid import RealDebridError, RealDebridSessionPool

    torrent_id = req.get("torrent_id")
    with state.lock:
        if not state.handshake_done:
            return _err(req, "bad_request", "handshake required before rd_check_pending")
        if not state.rd_token:
            return _err(req, _RD_ERR_NO_TOKEN, _RD_NO_TOKEN_MSG)
        rd_token = state.rd_token
        if not isinstance(torrent_id, str) or not torrent_id:
            return _err(req, "bad_request", "torrent_id must be a non-empty string")
        strategy = _resolve_strategy(state, req.get("strategy"))
        rd_settings = _rd_settings(state)
        min_size_mb = _coerce_int_setting(rd_settings.get("min_size_mb"), min_value=0)
        if min_size_mb is None:
            min_size_mb = 500
        if getattr(state, "rd_session", None) is None:
            if getattr(state, "rd_pool", None) is None:
                state.rd_pool = RealDebridSessionPool(max_size=16)
            pool = state.rd_pool
        else:
            pool = None

    started = time.monotonic()
    pooled_session = None
    pooled_gen = 0
    broken = False
    try:
        deadline = time.monotonic() + 50.0
        if pool is not None:
            pooled_session, pooled_gen = pool.acquire()
        try:
            client = _rd_client(
                state,
                token_override=rd_token,
                min_size_mb=min_size_mb,
                deadline=deadline,
                session=pooled_session,
            )
        except TypeError:
            client = _rd_client(state, deadline=deadline)
        try:
            result = client.check_torrent(torrent_id, strategy=strategy, magnet="")
        finally:
            client.close()
    except RealDebridError as e:
        broken = True
        code = _classify_rd_error(str(e))
        if code == _RD_ERR_SELECT_FILES:
            _mark_rd_torrent_bad(state, torrent_id)
        rd_outcome_log.log_check(
            outcome="error", elapsed_ms=_elapsed_ms(started),
            torrent_id=torrent_id, error_code=code,
        )
        return _err(req, code, str(e))
    except Exception as e:
        broken = True
        rd_outcome_log.log_check(
            outcome="error", elapsed_ms=_elapsed_ms(started),
            torrent_id=torrent_id, error_code=_RD_ERR_INTERNAL,
        )
        return _err(req, _RD_ERR_INTERNAL, f"{type(e).__name__}: <redacted>")
    finally:
        if pool is not None and pooled_session is not None:
            pool.release(pooled_session, pooled_gen, broken=broken)

    status = result.get("status")
    if status == "completed":
        links = result.get("links", [])
        # Joined to the original send row by torrent_id. This pair is the only
        # thing that separates "pending, done four minutes later" from
        # "pending, still nothing days on" — without it every pending row in
        # the log looks identical.
        rd_outcome_log.log_check(
            outcome="completed", elapsed_ms=_elapsed_ms(started),
            torrent_id=torrent_id, rd_status="downloaded",
            progress=100, link_count=len(links),
        )
        return _ok(req, {
            "status": "completed",
            "torrent_id": torrent_id,
            "name": result.get("name", ""),
            "links": links,
        })
    if status == "missing":
        rd_outcome_log.log_check(
            outcome="missing", elapsed_ms=_elapsed_ms(started), torrent_id=torrent_id,
        )
        return _ok(req, {"status": "missing", "torrent_id": torrent_id})
    rd_outcome_log.log_check(
        outcome="pending", elapsed_ms=_elapsed_ms(started), torrent_id=torrent_id,
        rd_status=result.get("rd_status", ""), progress=result.get("progress", 0),
    )
    return _ok(req, {
        "status": "pending",
        "torrent_id": torrent_id,
        "name": result.get("name", ""),
        "rd_status": result.get("rd_status", ""),
        "progress": result.get("progress", 0),
    })


def _close_javdb_pool(state: DaemonState) -> None:
    pool = getattr(state, "javdb_pool", None)
    if pool is not None:
        try:
            pool.close_all()
        except Exception:
            pass


def _close_sehuatang_pool(state: DaemonState) -> None:
    pool = getattr(state, "sehuatang_pool", None)
    if pool is not None:
        try:
            pool.close_all()
        except Exception:
            pass


def _close_rd_session(state: DaemonState) -> None:
    session = getattr(state, "rd_session", None)
    if session is not None:
        try:
            headers = getattr(session, "headers", None)
            if hasattr(headers, "pop"):
                headers.pop("Authorization", None)
            session.close()
        except Exception:
            pass
        state.rd_session = None
    pool = getattr(state, "rd_pool", None)
    if pool is not None:
        try:
            pool.close_all()
        except Exception:
            pass
    cache_lock = getattr(state, "rd_torrents_cache_lock", None)
    if cache_lock is not None:
        with cache_lock:
            state.rd_torrents_cache = None
            state.rd_torrents_cache_ts = 0.0
            if isinstance(getattr(state, "rd_bad_torrent_ids", None), dict):
                state.rd_bad_torrent_ids.clear()
    else:
        state.rd_torrents_cache = None
        state.rd_torrents_cache_ts = 0.0
        if isinstance(getattr(state, "rd_bad_torrent_ids", None), dict):
            state.rd_bad_torrent_ids.clear()


# ---------------------------------------------------------------------------
# 115 Cloud Offline commands
# ---------------------------------------------------------------------------

def _is_valid_p115_cookies(raw: str) -> bool:
    return p115.is_valid_p115_cookies(raw)


def _p115_settings(state: DaemonState) -> dict:
    settings = state.settings
    if not isinstance(settings, dict):
        return {}
    cfg = settings.get("p115")
    return cfg if isinstance(cfg, dict) else {}


def _close_p115_session(state: DaemonState) -> None:
    session = getattr(state, "p115_session", None)
    if session is not None:
        try:
            headers = getattr(session, "headers", None)
            if hasattr(headers, "pop"):
                headers.pop("Cookie", None)
            session.close()
        except Exception:
            pass
        state.p115_session = None
    sign_cache = getattr(state, "p115_sign_cache", None)
    if isinstance(sign_cache, dict):
        sign_cache.clear()


def _p115_client(state: DaemonState, deadline: float | None = None) -> p115.P115Client:
    """Build a P115Client reusing state.p115_session with synchronized Cookie header."""
    if not state.p115_cookies:
        raise p115.P115Error("p115_not_logged_in", "115 cookies not configured")
    if getattr(state, "p115_session", None) is None:
        import requests
        state.p115_session = requests.Session()
    session = state.p115_session
    sign_cache = getattr(state, "p115_sign_cache", None)
    client = p115.P115Client(
        cookies=state.p115_cookies,
        deadline=deadline,
        session=session,
        sign_cache=sign_cache,
    )
    if hasattr(client, "session") and client.session is not None:
        client.session.headers["Cookie"] = p115.format_p115_cookie_header(state.p115_cookies)
        client._shared_session = True
    return client


def _intern_ed2k(state: DaemonState, parsed: dict[str, Any]) -> tuple[str, bool]:
    key = parsed["dedupe_key"]
    existing = state.ed2k_to_handle.get(key)
    if existing is not None:
        return existing, True
    handle_id = f"e-{uuid.uuid4()}"
    state.ed2k_links[handle_id] = parsed["uri"]
    state.ed2k_to_handle[key] = handle_id
    return handle_id, False


def cmd_p115_qr_start(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_qr_start")
    deadline = time.monotonic() + P115_API_DEADLINE_SECS
    client = p115.P115Client(deadline=deadline)
    try:
        qr = client.qr_start()
    except p115.P115Error as e:
        return _err(req, e.code, e.message)
    finally:
        client.close()
    return _ok(req, {"qr": qr})


def cmd_p115_qr_poll(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_qr_poll")
    uid = req.get("uid")
    ts = req.get("time")
    sign = req.get("sign")
    if not isinstance(uid, str) or not uid or len(uid) > 256:
        return _err(req, "bad_request", "uid must be a non-empty string (<=256 chars)")
    if not isinstance(sign, str) or not sign or len(sign) > 256:
        return _err(req, "bad_request", "sign must be a non-empty string (<=256 chars)")
    if type(ts) is not int or ts <= 0:
        return _err(req, "bad_request", "time must be a positive integer")

    deadline = time.monotonic() + P115_QR_POLL_DEADLINE_SECS
    client = p115.P115Client(deadline=deadline)
    try:
        poll = client.qr_poll(uid, ts, sign)
    except p115.P115Error as e:
        return _err(req, e.code, e.message)
    finally:
        client.close()
    return _ok(req, {"poll": poll})


def cmd_p115_qr_exchange(state: DaemonState, req: dict) -> dict:
    """Pure token exchange: never mutates state.p115_cookies or state.p115_session."""
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_qr_exchange")
    uid = req.get("uid")
    app = req.get("app")
    if not isinstance(uid, str) or not uid or len(uid) > 256:
        return _err(req, "bad_request", "uid must be a non-empty string (<=256 chars)")
    if not isinstance(app, str) or app not in ALLOWED_P115_QR_APPS:
        return _err(req, "bad_request", f"app must be one of {ALLOWED_P115_QR_APPS}")

    deadline = time.monotonic() + P115_API_DEADLINE_SECS
    client = p115.P115Client(deadline=deadline)
    try:
        exchange = client.qr_exchange(uid, app)
    except p115.P115Error as e:
        return _err(req, e.code, e.message)
    finally:
        client.close()
    return _ok(req, {"exchange": exchange})


def cmd_p115_set_cookies(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_set_cookies")
    cookies = req.get("cookies")
    if cookies is None or cookies == "":
        _close_p115_session(state)
        state.p115_cookies = {}
        return _ok(req, {"set": False, "uid_masked": ""})
    if not isinstance(cookies, str):
        return _err(req, "bad_request", "cookies must be a string or null")
    parsed = p115.parse_and_validate_p115_cookies(cookies)
    if parsed is None:
        return _err(req, "p115_cookies_invalid", "p115_cookies_invalid")
    new_cookies, _ = parsed
    if state.p115_cookies != new_cookies:
        _close_p115_session(state)
    state.p115_cookies = new_cookies
    return _ok(req, {
        "set": True,
        "uid_masked": p115.mask_p115_uid(new_cookies["UID"]),
    })


def cmd_p115_check_session(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_check_session")
    if not state.p115_cookies:
        return _err(req, "p115_not_logged_in", "115 cookies not configured")
    deadline = time.monotonic() + P115_API_DEADLINE_SECS
    client = _p115_client(state, deadline=deadline)
    try:
        session_info = client.check_session()
    except p115.P115Error as e:
        if e.code == "p115_auth_expired":
            _close_p115_session(state)
        return _err(req, e.code, e.message)
    finally:
        client.close()
    return _ok(req, {"session": session_info})


def cmd_p115_register_ed2k(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_register_ed2k")
    links_in = req.get("links")
    if not isinstance(links_in, list):
        return _err(req, "bad_request", "links must be a list of strings")
    if len(links_in) > MAX_REGISTER_ED2K:
        return _err(req, "bad_request", f"too many links (max {MAX_REGISTER_ED2K})")

    registered: list[dict[str, Any]] = []
    invalid: list[str] = []

    for raw in links_in:
        if not isinstance(raw, str):
            invalid.append(str(raw)[:64])
            continue
        parsed = p115.parse_ed2k_uri(raw)
        if parsed is None:
            invalid.append(raw.strip()[:64])
            continue
        handle_id, deduped = _intern_ed2k(state, parsed)
        registered.append({
            "handle_id": handle_id,
            "name": parsed["name"],
            "size_bytes": parsed["size_bytes"],
            "ed2k_redacted": parsed["redacted"],
            "deduped": deduped,
        })

    return _ok(req, {"registered": registered, "invalid": invalid})


def cmd_p115_forget_ed2k(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_forget_ed2k")
    handle_ids = req.get("handle_ids")
    if handle_ids is None:
        forgot = len(state.ed2k_links)
        state.ed2k_links.clear()
        state.ed2k_to_handle.clear()
        return _ok(req, {"forgot": forgot})
    if not isinstance(handle_ids, list) or not all(isinstance(h, str) for h in handle_ids):
        return _err(req, "bad_request", "handle_ids must be a list of strings or null")

    forgot = 0
    for hid in handle_ids:
        uri = state.ed2k_links.pop(hid, None)
        if uri is not None:
            parsed = p115.parse_ed2k_uri(uri)
            if parsed is not None:
                if state.ed2k_to_handle.get(parsed["dedupe_key"]) == hid:
                    state.ed2k_to_handle.pop(parsed["dedupe_key"], None)
            forgot += 1
    return _ok(req, {"forgot": forgot})


def cmd_p115_add_offline(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_add_offline")
    if not state.p115_cookies:
        return _err(req, "p115_not_logged_in", "115 cookies not configured")

    handle_ids = req.get("handle_ids")
    if (
        not isinstance(handle_ids, list)
        or len(handle_ids) == 0
        or len(handle_ids) > MAX_P115_BATCH_SIZE
        or not all(isinstance(h, str) and h for h in handle_ids)
    ):
        return _err(
            req,
            "bad_request",
            f"handle_ids must be a non-empty list of <= {MAX_P115_BATCH_SIZE} strings",
        )

    if "wp_path_id" in req and req["wp_path_id"] is not None:
        wp_path_id = req["wp_path_id"]
        if not isinstance(wp_path_id, str) or not p115.is_valid_wp_path_id(wp_path_id):
            return _err(req, "bad_request", "wp_path_id must be empty or <=32 ASCII digits")
    else:
        cfg_wp = _p115_settings(state).get("wp_path_id", "")
        wp_path_id = cfg_wp if isinstance(cfg_wp, str) and p115.is_valid_wp_path_id(cfg_wp) else ""

    items: list[tuple[str, str]] = []
    unknown_handles: list[str] = []
    for hid in handle_ids:
        uri = state.ed2k_links.get(hid)
        if uri is None:
            unknown_handles.append(hid)
        else:
            items.append((hid, uri))

    # All unknown handles: zero upstream HTTP calls.
    if not items:
        return _ok(req, {
            "batch": {
                "results": [],
                "unknown_handles": unknown_handles,
                "circuit_break": None,
            }
        })

    deadline = time.monotonic() + P115_API_DEADLINE_SECS
    client = _p115_client(state, deadline=deadline)
    try:
        out = client.add_offline_urls(items, wp_path_id=wp_path_id)
    except p115.P115Error as e:
        if e.code == "p115_auth_expired":
            _close_p115_session(state)
        return _err(req, e.code, e.message)
    finally:
        client.close()

    if out.get("circuit_break") == "p115_auth_expired":
        _close_p115_session(state)

    return _ok(req, {
        "batch": {
            "results": out["results"],
            "unknown_handles": unknown_handles,
            "circuit_break": out.get("circuit_break"),
        }
    })


def cmd_p115_task_list(state: DaemonState, req: dict) -> dict:
    if not state.handshake_done:
        return _err(req, "bad_request", "handshake required before p115_task_list")
    if not state.p115_cookies:
        return _err(req, "p115_not_logged_in", "115 cookies not configured")
    page_raw = req.get("page", 1)
    if page_raw is None:
        page = 1
    elif type(page_raw) is int and P115_TASK_LIST_MIN_PAGE <= page_raw <= P115_TASK_LIST_MAX_PAGE:
        page = page_raw
    else:
        return _err(
            req,
            "bad_request",
            f"page must be an integer in {P115_TASK_LIST_MIN_PAGE}..{P115_TASK_LIST_MAX_PAGE}",
        )

    deadline = time.monotonic() + P115_API_DEADLINE_SECS
    client = _p115_client(state, deadline=deadline)
    try:
        tl = client.task_list(page=page)
    except p115.P115Error as e:
        if e.code == "p115_auth_expired":
            _close_p115_session(state)
        return _err(req, e.code, e.message)
    finally:
        client.close()
    return _ok(req, {"task_list": tl})


def cmd_shutdown(state: DaemonState, req: dict) -> dict:
    _close_rd_session(state)
    _close_p115_session(state)
    _close_javdb_pool(state)
    _close_sehuatang_pool(state)
    return _ok(req)


DISPATCH = {
    "hello": cmd_hello,
    "handshake": cmd_handshake,
    "ping": cmd_ping,
    "fetch_javdb": cmd_fetch_javdb,
    "fetch_sehuatang": cmd_fetch_sehuatang,
    "resolve_magnet": cmd_resolve_magnet,
    "resolve_magnets": cmd_resolve_magnets,
    "forget_magnets": cmd_forget_magnets,
    "register_magnets": cmd_register_magnets,
    "update_settings": cmd_update_settings,
    "set_cookies": cmd_set_cookies,
    "sehuatang_set_cookies": cmd_sehuatang_set_cookies,
    "cancel": cmd_cancel,
    "shutdown": cmd_shutdown,
    "rd_user": cmd_rd_user,
    "rd_set_token": cmd_rd_set_token,
    "rd_send_magnet": cmd_rd_send_magnet,
    "rd_check_pending": cmd_rd_check_pending,
    "p115_qr_start": cmd_p115_qr_start,
    "p115_qr_poll": cmd_p115_qr_poll,
    "p115_qr_exchange": cmd_p115_qr_exchange,
    "p115_set_cookies": cmd_p115_set_cookies,
    "p115_check_session": cmd_p115_check_session,
    "p115_register_ed2k": cmd_p115_register_ed2k,
    "p115_forget_ed2k": cmd_p115_forget_ed2k,
    "p115_add_offline": cmd_p115_add_offline,
    "p115_task_list": cmd_p115_task_list,
}


def dispatch(state: DaemonState, req: dict) -> dict:
    """Dispatch one parsed request dict and return the response dict.

    Catches and redacts uncaught exceptions so traceback content never
    crosses the IPC boundary.
    """
    cmd = req.get("cmd")
    handler = DISPATCH.get(cmd) if isinstance(cmd, str) else None
    if handler is None:
        return _err(req, "bad_request", f"unknown command: {cmd!r}")
    try:
        return handler(state, req)
    except Exception as e:
        return _err(req, "internal", f"{type(e).__name__}: <redacted>")


# ---------------------------------------------------------------------------
# Daemon loop
# ---------------------------------------------------------------------------

def _emit(stdout: IO[str], obj: dict) -> None:
    try:
        stdout.write(json.dumps(obj, ensure_ascii=False))
        stdout.write("\n")
        stdout.flush()
    except OSError as e:
        if isinstance(e, BrokenPipeError) or getattr(e, "errno", None) == errno.EPIPE:
            sys.exit(0)
        raise


def run_daemon(stdin: IO[str], stdout: IO[str],
               state: DaemonState | None = None) -> None:
    """Read JSON lines from `stdin`, write JSON-line responses to `stdout`.

    `fetch_javdb` commands are dispatched concurrently on a bounded worker pool
    (reusing pooled HTTP/2 sessions via `state.javdb_pool`) so multiplexed
    callers can scrape at high concurrency. State-mutating / barrier commands
    drain in-flight work before running synchronously so causal ordering is
    strictly preserved. Returns on `shutdown` command or stdin EOF.
    """
    state = state or DaemonState()
    owns_pool = state.javdb_pool is None
    if owns_pool:
        state.javdb_pool = JavDBSessionPool(
            max_size=_MAX_SIDECAR_WORKERS,
            factory=lambda: create_session(),
        )
    owns_sehuatang_pool = state.sehuatang_pool is None
    if owns_sehuatang_pool:
        state.sehuatang_pool = JavDBSessionPool(
            max_size=_MAX_SIDECAR_WORKERS,
            factory=lambda: sehuatang_scraper.create_sehuatang_session(),
        )
    emit_lock = threading.Lock()
    pipe_broken = threading.Event()
    in_flight: set[concurrent.futures.Future] = set()

    def _safe_emit(obj: dict) -> None:
        with emit_lock:
            _emit(stdout, obj)

    def _run_worker(req: dict) -> None:
        resp = dispatch(state, req)
        try:
            _safe_emit(resp)
        except SystemExit:
            pipe_broken.set()

    def _drain_in_flight() -> None:
        if not in_flight:
            return
        concurrent.futures.wait(in_flight)
        in_flight.clear()

    javdb_executor = concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_JAVDB_WORKERS)
    rd_executor = concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_RD_WORKERS)
    try:
        while not pipe_broken.is_set():
            line = stdin.readline()
            if not line:
                return
            line = line.strip()
            if not line:
                continue

            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                _drain_in_flight()
                _safe_emit({
                    "ok": False,
                    "request_id": None,
                    "error": {"code": "bad_request",
                              "message": "invalid JSON line",
                              "internal": ""},
                })
                continue

            if not isinstance(req, dict):
                _drain_in_flight()
                _safe_emit({
                    "ok": False,
                    "request_id": None,
                    "error": {"code": "bad_request",
                              "message": "request must be a JSON object",
                              "internal": ""},
                })
                continue

            cmd = req.get("cmd")
            if isinstance(cmd, str) and cmd in _CONCURRENT_COMMANDS:
                done = {f for f in in_flight if f.done()}
                if done:
                    in_flight.difference_update(done)
                target_exec = (
                    javdb_executor
                    if cmd in ("fetch_javdb", "fetch_sehuatang")
                    else rd_executor
                )
                in_flight.add(target_exec.submit(_run_worker, req))
                continue

            _drain_in_flight()
            is_shutdown = cmd == "shutdown"
            resp = dispatch(state, req)
            _safe_emit(resp)
            if is_shutdown:
                return
    finally:
        _drain_in_flight()
        javdb_executor.shutdown(wait=True)
        rd_executor.shutdown(wait=True)
        _close_rd_session(state)
        _close_p115_session(state)
        _close_javdb_pool(state)
        if owns_pool:
            state.javdb_pool = None
        _close_sehuatang_pool(state)
        if owns_sehuatang_pool:
            state.sehuatang_pool = None


# ---------------------------------------------------------------------------
# CLI entry
# ---------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="sidecar")
    parser.add_argument(
        "--daemon", action="store_true",
        help="Run as JSON-lines daemon over stdin/stdout (M3 default).",
    )
    parser.parse_args(argv[1:])

    # Initialize logging before handshake. Log dir resolution is delegated to
    # app_logging's fallback chain (JAVDB_LOG_DIR > %LOCALAPPDATA%); the Rust
    # caller is responsible for setting the env var if a specific path is
    # required.
    import logging

    from app_logging import setup_logging
    log_file = setup_logging()
    # The outcome log rides in whatever directory debug.log resolved to; if
    # logging itself could not get a file, we must NOT invent a path of our own.
    #
    # Truthiness of `log_file` is not that signal: setup_logging returns the
    # LAST ATTEMPTED path even when every candidate failed and it degraded to
    # console-only. Trusting it there put `rd_outcomes.jsonl` in the process's
    # current working directory — on Linux, where neither JAVDB_LOG_DIR nor
    # LOCALAPPDATA is set, that is every single run. Ask the root logger whether
    # a file handler actually got attached instead.
    file_backed = any(isinstance(h, logging.FileHandler)
                      for h in logging.getLogger().handlers)
    rd_outcome_log.configure(log_file.parent if (log_file and file_backed) else None)

    run_daemon(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":  # pragma: no cover — script entry guard
    sys.exit(main(sys.argv))
