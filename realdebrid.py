"""Real-Debrid API 模組

文件：https://api.real-debrid.com/
"""

import base64
import os
import queue
import re
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

import requests

from app_logging import get_logger

logger = get_logger(__name__)

API_BASE = "https://api.real-debrid.com/rest/1.0"
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".webm"}
_CODE_RX = re.compile(r"\b([A-Za-z]{2,6})[-_]?(\d{3,5})\b")
_BTIH_HEX_RX = re.compile(r"urn:btih:([a-fA-F0-9]{40})(?=&|$)", re.IGNORECASE)
_BTIH_B32_RX = re.compile(r"urn:btih:([a-zA-Z2-7]{32})(?=&|$)", re.IGNORECASE)
_REUSABLE_RD_STATUSES = frozenset({
    "downloaded",
    "waiting_files_selection",
    "magnet_conversion",
    "queued",
    "downloading",
    "compressing",
    "uploading",
})
_TERMINAL_RD_STATUSES = frozenset({"error", "magnet_error", "virus", "dead"})
# 尚未完成選檔的狀態：複用這類 torrent 時不能當作已選檔。
_PRE_SELECTION_RD_STATUSES = frozenset({"magnet_conversion", "waiting_files_selection"})


MAX_RETRY_AFTER_SECONDS = 10
SELECT_FILES_5XX_MAX_RETRIES = 3
_SELECT_FILES_5XX_BACKOFFS = (1.0, 2.0, 4.0)
_REBUILD_MIN_REMAINING_SECS = 5.0
_HTTP_5XX_MSG_RX = re.compile(r"^HTTP 5\d\d\b")


class RealDebridError(Exception):
    def __init__(self, message: str = "", *, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class RealDebridSessionPool:
    """Thread-safe LIFO pool of reusable `requests.Session` instances for RD."""

    def __init__(self, max_size: int = 16, factory: Optional[Callable[[], requests.Session]] = None):
        self._max_size = max(1, int(max_size))
        self._factory = factory or self._default_factory
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=self._max_size)
        self._lock = threading.Lock()
        self._generation = 0

    @staticmethod
    def _default_factory() -> requests.Session:
        from requests.adapters import HTTPAdapter

        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        return s

    def acquire(self) -> tuple[requests.Session, int]:
        with self._lock:
            gen = self._generation
        while True:
            try:
                session, item_gen = self._pool.get_nowait()
            except queue.Empty:
                break
            if item_gen == gen:
                return session, gen
            self._close_quietly(session)
        return self._factory(), gen

    def release(self, session: requests.Session, gen: int, *, broken: bool = False) -> None:
        if broken:
            self._close_quietly(session)
            return
        with self._lock:
            stale = gen != self._generation
        if stale:
            self._close_quietly(session)
            return
        try:
            self._pool.put_nowait((session, gen))
        except queue.Full:
            self._close_quietly(session)

    def close_all(self) -> None:
        with self._lock:
            self._generation += 1
        while True:
            try:
                session, _gen = self._pool.get_nowait()
            except queue.Empty:
                break
            self._close_quietly(session)

    @staticmethod
    def _close_quietly(session) -> None:
        try:
            headers = getattr(session, "headers", None)
            if hasattr(headers, "pop"):
                headers.pop("Authorization", None)
            close_fn = getattr(session, "close", None)
            if callable(close_fn):
                close_fn()
        except Exception:  # nosec B110
            pass


class _RdRateLimiter:
    """Thread-safe Token Bucket + global HTTP 429 cooldown for Real-Debrid."""

    def __init__(self, rate_per_sec: float = 2.0, burst: float = 2.0):
        self._rate = max(0.1, float(rate_per_sec))
        self._burst = max(1.0, float(burst))
        self._tokens = self._burst
        self._last_refill = time.monotonic()
        self._cooldown_until = 0.0
        self._lock = threading.Lock()

    def acquire(self, deadline: Optional[float] = None) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                if now < self._cooldown_until:
                    wait_s = self._cooldown_until - now
                else:
                    elapsed = max(0.0, now - self._last_refill)
                    self._tokens = min(self._burst, self._tokens + elapsed * self._rate)
                    self._last_refill = now
                    if self._tokens >= 1.0:
                        self._tokens -= 1.0
                        return
                    wait_s = (1.0 - self._tokens) / self._rate

            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or wait_s > remaining:
                    raise RealDebridError("HTTP 429: 請求超過時間預算")
            time.sleep(min(wait_s, 1.0))

    def notify_rate_limited(self, retry_after_secs: float) -> None:
        cooldown = max(0.0, min(float(retry_after_secs), float(MAX_RETRY_AFTER_SECONDS)))
        with self._lock:
            until = time.monotonic() + cooldown
            if until > self._cooldown_until:
                self._cooldown_until = until
            self._last_refill = max(self._last_refill, self._cooldown_until)
            self._tokens = 0.0


class RealDebrid:
    def __init__(
        self,
        token: str,
        min_size_mb: int = 500,
        deadline: Optional[float] = None,
        session: Optional[requests.Session] = None,
        rate_limiter: Optional[_RdRateLimiter] = None,
    ):
        if not token:
            raise RealDebridError("RD_API_TOKEN 未設定，請編輯 .env 檔案貼上 token")
        if session is not None:
            self.session = session
            self._shared_session = True
        else:
            self.session = requests.Session()
            self._shared_session = False
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.min_size_mb = min_size_mb
        self.deadline = deadline
        self._rate_limiter = rate_limiter

    def close(self):
        if not getattr(self, "_shared_session", False):
            self.session.close()

    def user(self) -> dict:
        """取得使用者帳號資訊"""
        return self._request("GET", "/user")

    _NETWORK_RETRY_BACKOFFS = (1.0, 2.5)
    _IDEMPOTENT_RETRY_METHODS = frozenset({"GET", "DELETE"})

    def _request(self, method: str, path: str, _retry_count: int = 0, deadline: Optional[float] = None, **kwargs):
        dl = deadline if deadline is not None else self.deadline
        url = f"{_resolve_rd_api_base()}{path}"
        logger.debug(f"→ {method} {path} {self._redact_log_kwargs(kwargs)}")

        resp = None
        last_net_exc: Optional[requests.RequestException] = None
        for net_attempt in range(len(self._NETWORK_RETRY_BACKOFFS) + 1):
            if dl is not None and dl - time.monotonic() <= 0:
                if last_net_exc is not None:
                    raise RealDebridError(f"網路連線異常: {type(last_net_exc).__name__}") from last_net_exc
                raise RealDebridError("HTTP 429: 請求超過時間預算")

            if self._rate_limiter is not None:
                try:
                    self._rate_limiter.acquire(deadline=dl)
                except RealDebridError:
                    if last_net_exc is not None:
                        raise RealDebridError(f"網路連線異常: {type(last_net_exc).__name__}") from last_net_exc
                    raise

            if dl is not None:
                remaining = dl - time.monotonic()
                if remaining <= 0:
                    if last_net_exc is not None:
                        raise RealDebridError(f"網路連線異常: {type(last_net_exc).__name__}") from last_net_exc
                    raise RealDebridError("HTTP 429: 請求超過時間預算")
                http_timeout = min(30.0, max(0.001, remaining))
            else:
                http_timeout = 30.0

            try:
                resp = self.session.request(method, url, timeout=http_timeout, allow_redirects=False, **kwargs)
                break
            except requests.RequestException as exc:
                last_net_exc = exc
                is_transient = isinstance(exc, (requests.ConnectionError, requests.Timeout))
                if is_transient and method.upper() not in self._IDEMPOTENT_RETRY_METHODS:
                    # Non-idempotent request (e.g. POST /torrents/addMagnet): RD may already have
                    # processed it (ReadTimeout / RemoteDisconnected). Only a ConnectTimeout proves
                    # the request never left, so only that is safe to resend.
                    is_transient = isinstance(exc, requests.ConnectTimeout)
                if not is_transient or net_attempt >= len(self._NETWORK_RETRY_BACKOFFS):
                    logger.error("RD 網路連線異常 (%s)", type(exc).__name__)
                    raise RealDebridError(f"網路連線異常: {type(exc).__name__}") from exc
                wait_s = self._NETWORK_RETRY_BACKOFFS[net_attempt]
                if dl is not None:
                    remaining = dl - time.monotonic()
                    if remaining <= 0 or wait_s >= remaining:
                        logger.error("RD 網路連線異常 (%s)，剩餘時間不足以重試", type(exc).__name__)
                        raise RealDebridError(f"網路連線異常: {type(exc).__name__}") from exc
                logger.warning(
                    "RD 網路連線異常 (%s)，等待 %.1fs 後重試（第 %d/%d 次）",
                    type(exc).__name__,
                    wait_s,
                    net_attempt + 1,
                    len(self._NETWORK_RETRY_BACKOFFS),
                )
                if wait_s > 0:
                    time.sleep(wait_s)

        assert resp is not None
        logger.debug(f"← HTTP {resp.status_code} ({len(resp.content)} bytes)")

        if resp.status_code == 429:
            if self._rate_limiter is not None:
                self._rate_limiter.notify_rate_limited(self._parse_retry_after(resp))
            return self._retry_after_rate_limit(resp, method, path, _retry_count, kwargs, deadline=dl)

        self._raise_for_status(resp)

        if resp.status_code == 204 or not resp.content:
            return None
        try:
            result = resp.json()
        except ValueError as exc:
            raise RealDebridError("RD API 回傳無效 JSON") from exc
        self._log_torrent_info_summary(result)
        return result

    _SENSITIVE_HEADERS = ("authorization", "proxy-authorization", "cookie")

    @staticmethod
    def _truncate(value, limit: int = 80) -> str:
        s = str(value)
        return s[:limit] + "..." if len(s) > limit else s

    @staticmethod
    def _redact_data_field(key: str, value) -> str:
        return "<redacted>" if key == "magnet" else RealDebrid._truncate(value)

    @staticmethod
    def _redact_header_field(name: str, value) -> str:
        # case-insensitive match; any header that authenticates the
        # request gets fully redacted (don't even keep the prefix).
        if name.lower() in RealDebrid._SENSITIVE_HEADERS:
            return "<redacted>"
        return RealDebrid._truncate(value)

    @staticmethod
    def _redact_log_kwargs(kwargs: dict) -> dict:
        """產生 debug log 用的 kwargs；magnet / Authorization 全遮蔽，其餘欄位 80 字截斷。
        實際送出的 kwargs 不變。

        Bearer token 平時掛在 ``self.session.headers["Authorization"]``，不會出現
        在每個 ``_request`` 的 kwargs 裡——但如果未來有人在 ``_request`` 加上
        ``headers=`` per-request override，這條 defense-in-depth 確保 Authorization
        值不會洩進 debug log（F-09 / Authorization redaction）。
        """
        log: dict = {}
        if "data" in kwargs:
            log["data"] = {k: RealDebrid._redact_data_field(k, v) for k, v in kwargs["data"].items()}
        if "headers" in kwargs:
            log["headers"] = {k: RealDebrid._redact_header_field(k, v) for k, v in kwargs["headers"].items()}
        return log

    def _retry_after_rate_limit(self, resp, method: str, path: str, retry_count: int, kwargs: dict, deadline: Optional[float] = None):
        """429 自動重試（最多 3 次）"""
        if retry_count >= 3:
            logger.error("429 重試 3 次仍失敗")
            raise RealDebridError("HTTP 429: 請求頻率過高，請稍後再試")
        dl = deadline if deadline is not None else self.deadline
        parsed = self._parse_retry_after(resp)
        wait = min(max(parsed, 0.0), float(MAX_RETRY_AFTER_SECONDS))
        if dl is not None:
            remaining = dl - time.monotonic()
            if remaining <= 0:
                raise RealDebridError("HTTP 429: 請求超過時間預算")
            wait = min(wait, max(0.0, remaining))
        if wait > 0:
            logger.warning(f"429 速率限制，等待 {wait}s 後重試（第 {retry_count + 1}/3 次）")
            time.sleep(wait)
        else:
            logger.warning(f"429 速率限制，立即重試（第 {retry_count + 1}/3 次）")
        return self._request(method, path, _retry_count=retry_count + 1, deadline=dl, **kwargs)

    @staticmethod
    def _raise_for_status(resp) -> None:
        """非 2xx 一律轉成 RealDebridError；401/403 給出特定訊息。"""
        if resp.status_code == 401:
            logger.error("API token 無效或已過期")
            raise RealDebridError("API token 無效或已過期", status_code=resp.status_code)
        if resp.status_code == 403:
            logger.error("帳號權限不足")
            raise RealDebridError("帳號權限不足（需要 Premium 會員）", status_code=resp.status_code)
        if 300 <= resp.status_code < 400:
            logger.error(f"HTTP {resp.status_code}: unexpected redirect")
            raise RealDebridError(f"HTTP {resp.status_code}: unexpected redirect", status_code=resp.status_code)
        if resp.ok:
            return
        msg = None
        # JSON parse / type errors are intentional fall-through to generic "API error".
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, str) and err:
                    msg = err[:80]
        except Exception:  # nosec B110
            pass
        if msg is None:
            msg = "API error"
        logger.error(f"HTTP {resp.status_code}: {msg}")
        raise RealDebridError(f"HTTP {resp.status_code}: {msg}", status_code=resp.status_code)

    @staticmethod
    def _log_torrent_info_summary(result) -> None:
        """對於 torrent_info，記錄重點欄位避免太冗長"""
        if not isinstance(result, dict) or "files" not in result:
            return
        logger.debug(
            f"  status={result.get('status')} progress={result.get('progress')} "
            f"files={len(result.get('files', []))} links={len(result.get('links', []))}"
        )

    @staticmethod
    def _parse_retry_after(resp) -> float:
        """從回應 header 取得 Retry-After 秒數，沒給就用指數退避"""
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return float(retry_after)
            except ValueError:
                pass
        # 預設退避：5 秒
        return 5.0

    def list_torrents(self, limit: int = 250) -> list[dict]:
        """取得帳號既有 torrents 清單"""
        result = self._request("GET", "/torrents", params={"limit": limit})
        return result if isinstance(result, list) else []

    @staticmethod
    def extract_btih_hex(magnet: str) -> Optional[str]:
        """從 magnet URI 抽出 40 碼小寫 hex BTIH（支援 40-hex 與 32-base32），失敗回 None。"""
        if not isinstance(magnet, str) or not magnet:
            return None
        try:
            s = magnet.strip()
            m_hex = _BTIH_HEX_RX.search(s)
            if m_hex:
                return m_hex.group(1).lower()
            m_b32 = _BTIH_B32_RX.search(s)
            if m_b32:
                return base64.b32decode(m_b32.group(1).upper()).hex().lower()
        except Exception:  # nosec B110
            return None
        return None

    def add_magnet(self, magnet: str) -> str:
        """新增磁力，回傳 torrent id"""
        result = self._request("POST", "/torrents/addMagnet", data={"magnet": magnet})
        if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]:
            raise RealDebridError("RD API 回傳無效的 torrent id")
        return result["id"]

    def torrent_info(self, torrent_id: str) -> dict:
        return self._request("GET", f"/torrents/info/{torrent_id}")

    @staticmethod
    def _is_5xx_error(exc: RealDebridError) -> bool:
        if exc.status_code is not None:
            return 500 <= exc.status_code < 600
        return bool(_HTTP_5XX_MSG_RX.match(str(exc)))

    @staticmethod
    def _is_select_files_5xx(exc: RealDebridError) -> bool:
        if exc.status_code is not None:
            return 500 <= exc.status_code < 600
        msg = str(exc)
        return bool(_HTTP_5XX_MSG_RX.match(msg)) or msg.startswith("RD 選檔失敗 (")

    def select_files(self, torrent_id: str, file_ids: list[int] | str = "all"):
        files_param = file_ids if isinstance(file_ids, str) else ",".join(str(i) for i in file_ids)
        path = f"/torrents/selectFiles/{torrent_id}"
        payload = {"files": files_param}
        for attempt in range(SELECT_FILES_5XX_MAX_RETRIES + 1):
            try:
                self._request("POST", path, data=payload)
                return
            except RealDebridError as exc:
                if not self._is_5xx_error(exc):
                    raise
                if attempt >= SELECT_FILES_5XX_MAX_RETRIES:
                    logger.error(
                        "RD 選檔 5xx 重試 %d 次仍失敗: %s",
                        SELECT_FILES_5XX_MAX_RETRIES,
                        torrent_id,
                    )
                    raise RealDebridError(f"RD 選檔失敗 ({exc})", status_code=exc.status_code) from exc
                wait_s = _SELECT_FILES_5XX_BACKOFFS[attempt]
                dl = self.deadline
                if dl is not None:
                    remaining = dl - time.monotonic()
                    if remaining <= 0 or wait_s >= remaining:
                        logger.error(
                            "RD 選檔 5xx 剩餘時間不足以重試 (%.2fs < %.2fs): %s",
                            remaining,
                            wait_s,
                            torrent_id,
                        )
                        raise RealDebridError(f"RD 選檔失敗 ({exc})", status_code=exc.status_code) from exc
                logger.warning(
                    "RD 選檔遭遇伺服器錯誤 (%s)，等待 %.1fs 後重試（第 %d/%d 次）: %s",
                    exc,
                    wait_s,
                    attempt + 1,
                    SELECT_FILES_5XX_MAX_RETRIES,
                    torrent_id,
                )
                time.sleep(wait_s)

    def delete_torrent(self, torrent_id: str):
        try:
            self._request("DELETE", f"/torrents/delete/{torrent_id}")
        except RealDebridError as e:
            logger.warning(f"delete_torrent 清理失敗: {torrent_id} - {e}")

    def unrestrict_link(self, link: str) -> dict:
        return self._request("POST", "/unrestrict/link", data={"link": link})

    @staticmethod
    def _extract_code(magnet: str) -> str | None:
        """從磁力的 dn= 參數抽出 JAV 番號（如 SNOS-192, IPZZ-851）"""
        if not magnet:
            return None
        # urlparse + parse_qs 取代 r"dn=([^&]+)" — 那種 unbounded [^&]+ 會被
        # Sonar 認定為 polynomial backtracking。parse_qs 同時負責 `+`/`%XX`
        # 解碼，行為與原本 unquote(m.group(1)) 相同。
        parsed = urlparse(magnet)
        values = parse_qs(parsed.query, keep_blank_values=True).get("dn")
        if not values:
            return None
        name = values[0]
        # 比對 ABCD-1234 / ABCDEF-12345 等格式（2-6 字母 + 3-5 數字）
        code_match = _CODE_RX.search(name)
        if code_match:
            return f"{code_match.group(1).upper()}-{code_match.group(2)}"
        return None

    @staticmethod
    def _filename_matches_code(filename: str, code: str) -> bool:
        """檔名是否含番號（容忍大小寫、底線/橫線、有無分隔符）"""
        if not code:
            return False
        name = filename.upper().replace("_", "-")
        code_up = code.upper()
        # 接受 SNOS-192 或 SNOS192（去掉橫線）
        return code_up in name or code_up.replace("-", "") in name.replace("-", "")

    def pick_files(self, files: list[dict], strategy: str = "smart", magnet: str = "") -> list[int]:
        """根據策略決定要選哪些檔案，回傳 file id 清單"""
        if not files:
            return []
        if strategy == "all":
            return [f["id"] for f in files]
        if strategy == "video":
            return self._pick_video(files)
        if strategy == "smart":
            return self._pick_smart(files, magnet)
        return self._pick_largest(files)

    @staticmethod
    def _pick_video(files: list[dict]) -> list[int]:
        picked = [f for f in files if Path(f["path"]).suffix.lower() in VIDEO_EXTS]
        return [f["id"] for f in picked] or [max(files, key=lambda f: f["bytes"])["id"]]

    @staticmethod
    def _pick_largest(files: list[dict]) -> list[int]:
        """largest：只選最大的影片檔；如果沒影片副檔名就選最大檔"""
        videos = [f for f in files if Path(f["path"]).suffix.lower() in VIDEO_EXTS]
        candidates = videos if videos else files
        return [max(candidates, key=lambda f: f["bytes"])["id"]]

    def _pick_smart(self, files: list[dict], magnet: str) -> list[int]:
        min_bytes = self.min_size_mb * 1024 * 1024

        code = self._extract_code(magnet) if magnet else None
        if code:
            ids = self._smart_code_match(files, code, min_bytes)
            if ids:
                return ids

        ids = self._smart_size_filter(files, min_bytes)
        if ids:
            return ids

        logger.warning(f"smart 策略：沒有檔案 >= {self.min_size_mb}MB，退回選最大檔")
        return [max(files, key=lambda f: f["bytes"])["id"]]

    def _smart_code_match(self, files: list[dict], code: str, min_bytes: int) -> list[int]:
        code_matches = [
            f for f in files
            if Path(f["path"]).suffix.lower() in VIDEO_EXTS
            and self._filename_matches_code(Path(f["path"]).name, code)
        ]
        if not code_matches:
            logger.debug(f"smart 策略：番號 {code} 沒有檔名匹配，退回 size 門檻")
            return []
        size_filtered = [f for f in code_matches if f["bytes"] >= min_bytes]
        final = size_filtered if size_filtered else code_matches
        logger.info(
            f"smart 策略：番號 {code} 匹配 {len(code_matches)} 個影片檔，"
            f"套用 {self.min_size_mb}MB 門檻後保留 {len(final)} 個"
        )
        return [f["id"] for f in final]

    def _smart_size_filter(self, files: list[dict], min_bytes: int) -> list[int]:
        picked = [
            f for f in files
            if Path(f["path"]).suffix.lower() in VIDEO_EXTS and f["bytes"] >= min_bytes
        ]
        if not picked:
            return []
        logger.debug(f"smart 策略：size 門檻 {self.min_size_mb}MB，符合 {len(picked)}/{len(files)} 個")
        return [f["id"] for f in picked]

    def process_magnet(
        self,
        magnet: str,
        strategy: str = "smart",
        cache_wait: int = 15,
        progress: Optional[Callable[[str], None]] = None,
        observer: Optional[Callable[[str], None]] = None,
        existing_torrents: Optional[dict[str, dict]] = None,
        on_bad_torrent: Optional[Callable[[str], None]] = None,
    ) -> dict:
        """加磁力 → 選檔案 → 等待 cache_wait 秒 → 判定快取狀態

        回傳格式：
        - 已快取：{"status": "completed", "name": ..., "torrent_id": ..., "links": [...]}
        - 未快取：{"status": "pending", "name": ..., "torrent_id": ..., "progress": ..., "rd_status": ...}

        注意：未快取或解析中（magnet_conversion）都會保留 RD 上的 torrent，回傳 pending
        只有 magnet_error 會真正刪除並丟出例外

        `observer` 是純觀測用的可選 callback：每輪拿到 RD status 就回報一次，讓
        呼叫端能記錄狀態轉移（rd_outcome_log 用它區分「RD 端排隊」與「實際在
        下載」——回傳的 dict 只有終局 status，看不出中間走過哪裡）。刻意做成
        callback 而不是擴充回傳 dict：回傳值會經 sidecar → Rust 的 tagged enum
        反序列化，而 Rust 在開發機上編不過，改回傳結構等於交付無法驗證的東西。
        observer 丟出的例外一律吞掉，記錄失敗不得影響送出。

        `on_bad_torrent` 是選檔 5xx 耗盡導致某個 torrent_id 被棄用時的通知 callback，
        丟出的例外同樣吞掉。
        """
        def observe(status: str):
            if observer and status:
                try:
                    observer(status)
                except Exception:
                    pass

        def mark_bad_torrent(bad_id: str) -> None:
            if on_bad_torrent and bad_id:
                try:
                    on_bad_torrent(bad_id)
                except Exception:
                    pass

        def log(msg: str):
            logger.info(msg)
            if progress:
                progress(msg)

        rebuilt = False

        def can_rebuild() -> bool:
            if rebuilt:
                return False
            dl = self.deadline
            if dl is None:
                return True
            return dl - time.monotonic() > _REBUILD_MIN_REMAINING_SECS

        magnet_hash = self._extract_magnet_hash(magnet)
        logger.info(f"=== 開始處理磁力 [{magnet_hash}] ===")

        torrent_id: Optional[str] = None
        info: Optional[dict] = None
        files_selected = False
        last_status = ""
        last_progress = 0

        if existing_torrents:
            btih = self.extract_btih_hex(magnet)
            existing = existing_torrents.get(btih) if btih else None
            if isinstance(existing, dict):
                existing_id = existing.get("id")
                existing_status = existing.get("status", "")
                if (
                    isinstance(existing_id, str)
                    and existing_id
                    and existing_status in _REUSABLE_RD_STATUSES
                ):
                    btih8 = btih[:8]
                    logger.info(
                        "偵測到既有 RD torrent，嘗試複用 [%s] torrent_id=%s",
                        btih8,
                        existing_id,
                    )
                    reused_info: Optional[dict] = None
                    try:
                        fetched = self.torrent_info(existing_id)
                        if isinstance(fetched, dict):
                            reused_info = fetched
                    except RealDebridError as exc:
                        logger.info(
                            "既有 RD torrent [%s] torrent_id=%s 查詢失敗 (%s)，改為新建磁力",
                            btih8,
                            existing_id,
                            type(exc).__name__,
                        )

                    if reused_info is not None:
                        cur_status = reused_info.get("status", "")
                        if cur_status in _TERMINAL_RD_STATUSES or cur_status not in _REUSABLE_RD_STATUSES:
                            logger.info(
                                "既有 RD torrent [%s] torrent_id=%s 狀態不可複用 (%s)，改為新建磁力",
                                btih8,
                                existing_id,
                                cur_status,
                            )
                        elif cur_status == "downloaded":
                            if reused_info.get("links"):
                                observe("downloaded")
                                log("複用既有已完成 torrent，取得下載連結")
                                results = self._collect_links(reused_info)
                                logger.info(
                                    f"=== 磁力 [{magnet_hash}] 複用已完成，{len(results)} 個連結 ==="
                                )
                                return {
                                    "status": "completed",
                                    "name": reused_info.get("filename", ""),
                                    "torrent_id": existing_id,
                                    "links": results,
                                }
                            logger.info(
                                "既有 RD torrent [%s] torrent_id=%s 為 downloaded 但無連結，改為新建磁力",
                                btih8,
                                existing_id,
                            )
                        else:
                            torrent_id = existing_id
                            info = reused_info
                            last_status = cur_status
                            last_progress = reused_info.get("progress", 0)
                            # magnet_conversion 也還沒選檔；之後轉成 waiting_files_selection
                            # 時主輪詢要照常選檔。
                            files_selected = cur_status not in _PRE_SELECTION_RD_STATUSES
                            observe(cur_status)
                            if cur_status == "waiting_files_selection":
                                try:
                                    self._select_files_during_wait(
                                        torrent_id, reused_info, strategy, magnet, log
                                    )
                                    files_selected = True
                                except RealDebridError as exc:
                                    if not self._is_select_files_5xx(exc):
                                        raise
                                    mark_bad_torrent(torrent_id)
                                    self.delete_torrent(torrent_id)
                                    if not can_rebuild():
                                        raise
                                    rebuilt = True
                                    files_selected = False
                                    log("既有 torrent 選檔失敗 (5xx)，刪除後重新建立磁力...")
                                    torrent_id = None
                                    info = None
                                    last_status = ""
                                    last_progress = 0

        if torrent_id is None:
            log("新增磁力...")
            torrent_id = self.add_magnet(magnet)
            logger.info(f"取得 torrent id: {torrent_id}")

        log(f"等待解析檔案清單（最多 {cache_wait} 秒）...")
        deadline = time.time() + cache_wait
        poll_count = 0

        while time.time() < deadline and (self.deadline is None or time.monotonic() < self.deadline):
            info = self.torrent_info(torrent_id)
            last_status = info.get("status", "")
            last_progress = info.get("progress", 0)
            observe(last_status)

            self._raise_if_terminal_failure(torrent_id, last_status, info)

            if last_status == "waiting_files_selection" and not files_selected:
                try:
                    self._select_files_during_wait(torrent_id, info, strategy, magnet, log)
                    files_selected = True
                    continue
                except RealDebridError as exc:
                    if not self._is_select_files_5xx(exc):
                        raise
                    mark_bad_torrent(torrent_id)
                    self.delete_torrent(torrent_id)
                    if not can_rebuild():
                        raise
                    rebuilt = True
                    files_selected = False
                    log("選檔失敗 (5xx)，刪除後重新建立磁力...")
                    torrent_id = self.add_magnet(magnet)
                    logger.info(f"重建取得 torrent id: {torrent_id}")
                    deadline = time.time() + cache_wait
                    poll_count = 0
                    continue

            if last_status == "downloaded":
                log("已快取，取得下載連結")
                results = self._collect_links(info)
                logger.info(f"=== 磁力 [{magnet_hash}] 已快取，{len(results)} 個連結 ===")
                return {
                    "status": "completed",
                    "name": info.get("filename", ""),
                    "torrent_id": torrent_id,
                    "links": results,
                }

            poll_count += 1
            if poll_count == 1:
                wait_s = 0.4
            elif poll_count == 2:
                wait_s = 0.8
            elif poll_count == 3:
                wait_s = 1.5
            else:
                wait_s = 2.5
            time.sleep(wait_s)

        return self._build_pending_result(
            info, torrent_id, last_status, last_progress,
            files_selected, magnet_hash, log,
        )

    @staticmethod
    def _extract_magnet_hash(magnet: str) -> str:
        """從磁力中抽出 BTIH hash 前 8 碼供 log 標記用；找不到時回傳 'unknown'。"""
        import re as _re
        # Bounded {1,128} 涵蓋 BTIH v1 (40 hex) 與 v2 (64 hex)，避免 Sonar
        # 對 unbounded `+` on `[a-fA-F0-9]` 的 super-linear 警告。
        m = _re.search(r"btih:([a-fA-F0-9]{1,128})", magnet)
        return m.group(1)[:8] if m else "unknown"

    def _raise_if_terminal_failure(self, torrent_id: str, status: str, info: dict) -> None:
        """magnet_error / error：刪除 torrent 並丟出對應例外。"""
        if status == "magnet_error":
            self.delete_torrent(torrent_id)
            raise RealDebridError(f"磁力解析失敗: {info.get('filename', '')}")
        if status == "error":
            self.delete_torrent(torrent_id)
            raise RealDebridError("下載失敗")

    @staticmethod
    def _format_picked_names(files: list[dict], picked: list[int]) -> str:
        picked_set = set(picked)
        return ", ".join(
            f"{Path(f['path']).name} ({f['bytes'] / 1024**3:.2f}GB)"
            for f in files if f["id"] in picked_set
        )

    def _select_files_during_wait(
        self, torrent_id: str, info: dict, strategy: str, magnet: str,
        log: Callable[[str], None],
    ) -> None:
        """waiting_files_selection 階段：列出檔案、套策略選檔、實際送 selectFiles。

        pick_files 結果為空時刪除 torrent 並丟出 RealDebridError。"""
        files = info.get("files", [])
        logger.debug(f"檔案清單 ({len(files)} 個):")
        for f in files:
            logger.debug(f"  id={f['id']} {Path(f['path']).name} ({f['bytes'] / 1024**3:.2f}GB)")
        picked = self.pick_files(files, strategy, magnet=magnet)
        if not picked:
            self.delete_torrent(torrent_id)
            raise RealDebridError("沒有可選的檔案")
        picked_names = self._format_picked_names(files, picked)
        log(f"選擇檔案 (策略={strategy}): {picked_names}")
        self.select_files(torrent_id, picked)

    @staticmethod
    def _build_pending_result(
        info: Optional[dict], torrent_id: str, last_status: str, last_progress,
        files_selected: bool, magnet_hash: str, log: Callable[[str], None],
    ) -> dict:
        """逾時或解析中：保留 RD torrent、組 pending 回傳。"""
        if not files_selected:
            log(f"解析中（{last_status}），加入待處理清單稍後重試")
        else:
            log(f"未快取（{last_status} {last_progress}%），加入待處理清單")
        logger.info(
            f"=== 磁力 [{magnet_hash}] 待處理 "
            f"(status={last_status}, files_selected={files_selected}) ==="
        )
        return {
            "status": "pending",
            "name": info.get("filename", "") if info else "",
            "torrent_id": torrent_id,
            "progress": last_progress,
            "rd_status": last_status,
            "files_selected": files_selected,
        }

    def check_torrent(self, torrent_id: str, strategy: str = "smart", magnet: str = "") -> dict:
        """查詢 torrent 目前狀態，必要時自動選檔案

        - 若狀態為 waiting_files_selection，會用指定策略自動選檔案再查一次
          （傳入 magnet 可讓 smart 策略使用番號比對）
        - 若已完成（downloaded），回傳 completed 與下載連結
        - 否則回傳 pending（含 RD 狀態與進度）
        - 找不到（404）回傳 missing
        """
        try:
            info = self.torrent_info(torrent_id)
        except RealDebridError as e:
            if "404" in str(e):
                logger.warning(f"torrent {torrent_id} 不存在於 RD")
                return {"status": "missing", "torrent_id": torrent_id}
            raise

        status = info.get("status", "")

        # 如果還沒選檔案，現在補選
        if status == "waiting_files_selection":
            files = info.get("files", [])
            picked = self.pick_files(files, strategy, magnet=magnet)
            if picked:
                picked_names = self._format_picked_names(files, picked)
                logger.info(f"重試時補選檔案 (策略={strategy}): {picked_names}")
                self.select_files(torrent_id, picked)
                # 立刻再查一次
                info = self.torrent_info(torrent_id)
                status = info.get("status", "")

        if status == "downloaded":
            results = self._collect_links(info)
            return {
                "status": "completed",
                "name": info.get("filename", ""),
                "torrent_id": torrent_id,
                "links": results,
            }
        return {
            "status": "pending",
            "name": info.get("filename", ""),
            "torrent_id": torrent_id,
            "progress": info.get("progress", 0),
            "rd_status": status,
        }

    def _collect_links(self, info: dict) -> list[dict]:
        """從 torrent info 取得所有 unrestrict 後的下載連結"""
        import concurrent.futures

        links = info.get("links", [])
        if not links:
            return []

        def _unrestrict_one(link: str) -> dict:
            try:
                unrestricted = self.unrestrict_link(link)
                logger.info(f"  ✓ {unrestricted.get('filename', '')} ({unrestricted.get('filesize', 0)} bytes)")
                return {
                    "original": link,
                    "download": unrestricted.get("download", ""),
                    "filename": unrestricted.get("filename", ""),
                    "filesize": unrestricted.get("filesize", 0),
                    "streamable": unrestricted.get("streamable", 0),
                }
            except RealDebridError as e:
                logger.warning(f"  ✗ unrestrict 失敗: {link} - {e}")
                return {
                    "original": link,
                    "download": "",
                    "filename": "",
                    "filesize": 0,
                    "streamable": 0,
                    "error": str(e),
                }

        if len(links) == 1:
            return [_unrestrict_one(links[0])]

        max_workers = min(4, len(links))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            return list(executor.map(_unrestrict_one, links))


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
        parsed = urlparse(s)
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


def _resolve_rd_api_base() -> str:
    import os

    override = os.environ.get("JAVDB_TEST_RD_API_BASE", "").strip()
    if override and _is_loopback_http_url(override):
        return override.rstrip("/")
    return API_BASE
