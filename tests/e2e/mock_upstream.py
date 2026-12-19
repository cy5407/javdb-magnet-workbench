"""Local mock upstream HTTP/1.1 server for E2E and integration testing.

Simulates 115 Cloud (QR login + offline download), Real-Debrid REST API v1.0,
and JavDB detail pages using stdlib ``ThreadingHTTPServer`` on ``127.0.0.1:0``.

Prints ``MOCK_SERVER_READY {"port":<int>}`` (flushed) to stdout once bound.
All responses use HTTP/1.1 keep-alive with exact ``Content-Length`` headers, and
all ``application/x-www-form-urlencoded`` bodies are decoded strictly as UTF-8.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import html
import json
import re
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# Allowlisted synthetic magnet BTIHs from scripts/release-scan-allowlist.txt
ALLOWLISTED_MAGNET_1 = (
    "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=SNOS-192"
)
ALLOWLISTED_MAGNET_2 = (
    "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&dn=SNOS-192"
)

DEFAULT_P115_COOKIES = {
    "UID": "12345678_A1_1700000000",
    "CID": "e2e_cid_value",
    "SEID": "e2e_seid_value",
    "KID": "e2e_kid_value",
    "EXTRA": "ignored",
}

DEFAULT_P115_TASKS_PAGE_1: list[dict[str, Any]] = [
    {
        "info_hash": "11111111111111111111111111111111",
        "name": "白豚_👑_已完成.mp4",
        "size": 5_368_709_120,
        "status": 2,
        "percentDone": 100.0,
        "file_id": "fid-101",
    },
    {
        "info_hash": "22222222222222222222222222222222",
        "name": "SNOS-192_下載中.mkv",
        "size": 3_221_225_472,
        "status": 1,
        "percentDone": 48.5,
        "file_id": "fid-102",
    },
    {
        "info_hash": "",
        "name": "無Hash任務A_排隊中.mp4",
        "size": 1_073_741_824,
        "status": 0,
        "percentDone": 0.0,
        "file_id": "fid-103",
    },
    {
        "info_hash": "",
        "name": "無Hash任務B_解析中_🎬.mp4",
        "size": 2_147_483_648,
        "status": 3,
        "percentDone": 10.0,
        "file_id": "fid-104",
    },
    {
        "info_hash": "55555555555555555555555555555555",
        "name": "解析狀態4_電影.mp4",
        "size": 1_610_612_736,
        "status": 4,
        "percentDone": 5.0,
        "file_id": "fid-105",
    },
    {
        "info_hash": "66666666666666666666666666666666",
        "name": "失敗任務_損毀.mp4",
        "size": 524_288_000,
        "status": -1,
        "percentDone": 0.0,
        "file_id": "fid-106",
    },
]

DEFAULT_P115_TASKS_PAGE_2: list[dict[str, Any]] = [
    {
        "info_hash": "77777777777777777777777777777777",
        "name": "第二頁任務_完結.mp4",
        "size": 4_294_967_296,
        "status": 2,
        "percentDone": 100.0,
        "file_id": "fid-201",
    },
]


def _default_scenario() -> dict[str, Any]:
    return {
        "p115": {
            "qr_start": None,
            "qr_poll_steps": [],
            "qr_exchange": None,
            "space_mode": "normal",
            "space_queue": [],
            "add_task_mode": "normal",
            "add_task_queue": [],
            "add_task_items": None,
            "task_list_mode": "normal",
            "task_list_queue": [],
            "task_lists": None,
            "delay_ms": 0,
            "sign_10004_fired": False,
        },
        "rd": {
            "user_status": 200,
            "user": {
                "username": "e2e_rd_user",
                "type": "premium",
                "expiration": "2030-01-01T00:00:00Z",
                "points": 1200,
            },
            "mode": "instant_cache",
            "pending_polls": 1,
            "torrent_modes": {},
            "add_magnet_failures_fired": {},
            "delay_ms": 0,
            "retry_after": "0",
            "torrents": {},
            "next_torrent_seq": 0,
        },
        "javdb": {
            "default_mode": "ok",
            "routes": {},
            "queue": [],
            "delay_ms": 0,
            "retry_after": "1",
        },
    }


def _deep_merge(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)
    return target


def _parse_cookie_header(cookie_header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in (cookie_header or "").split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _has_p115_auth_cookies(headers: dict[str, str]) -> bool:
    cookie_val = ""
    for k, v in headers.items():
        if k.lower() == "cookie":
            cookie_val = v
            break
    parsed = _parse_cookie_header(cookie_val)
    return all(bool(parsed.get(k)) for k in ("UID", "CID", "SEID", "KID"))


def _build_javdb_html(code: str, title: str, magnets: list[dict[str, Any]]) -> str:
    items_html = []
    for m in magnets:
        href = html.escape(str(m.get("magnet", ALLOWLISTED_MAGNET_1)), quote=True)
        name = html.escape(str(m.get("name", f"{code}-FHD")))
        size = html.escape(str(m.get("size", "5.67GB, 1個文件")))
        date = html.escape(str(m.get("date", "2026-05-01")))
        tags_html = "".join(
            f'<span class="tag is-info">{html.escape(str(t))}</span>'
            for t in (m.get("tags") or [])
        )
        items_html.append(
            f"""
      <div class="item">
        <div class="magnet-name">
          <a href="{href}">
            <span class="name">{name}</span>
            <span class="meta">{size}</span>
            {tags_html}
          </a>
        </div>
        <div class="date">
          <span class="time">{date}</span>
        </div>
      </div>"""
        )

    safe_code = html.escape(code)
    safe_title = html.escape(title)
    return f"""<!DOCTYPE html>
<html>
  <head><meta charset="utf-8"><title>{safe_code} | JavDB</title></head>
  <body>
    <h2 class="title is-4">
      <strong class="current-title">{safe_title}</strong>
    </h2>
    <div class="panel-block">
      <span class="value"><a href="/codes/{safe_code}">{safe_code}</a></span>
    </div>
    <div id="magnets-content">
      {"".join(items_html)}
    </div>
  </body>
</html>
"""


class MockUpstreamServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler]):
        self.state_lock = threading.Lock()
        self.scenario: dict[str, Any] = _default_scenario()
        self.requests_log: list[dict[str, Any]] = []
        super().__init__(server_address, handler_cls)

    def reset_state(self) -> None:
        with self.state_lock:
            self.scenario = _default_scenario()
            self.requests_log.clear()


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout clean after MOCK_SERVER_READY; suppress noisy access logs.
        return

    def _read_body(self) -> bytes:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return b""
        try:
            length = int(raw_len.strip())
        except ValueError:
            return b""
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _send_raw(
        self,
        status: int,
        body: bytes = b"",
        *,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_raw(
            status,
            body,
            content_type="application/json; charset=utf-8",
            headers=headers,
        )

    def _send_html(
        self,
        status: int,
        html_text: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = html_text.encode("utf-8")
        self._send_raw(
            status,
            body,
            content_type="text/html; charset=utf-8",
            headers=headers,
        )

    def _record_request(
        self,
        method: str,
        parsed_url: urllib.parse.ParseResult,
        body: bytes,
    ) -> tuple[dict[str, str], dict[str, list[str]], Any]:
        headers_dict = {k: v for k, v in self.headers.items()}
        content_type = (self.headers.get("Content-Type") or "").lower()
        body_text = body.decode("utf-8", errors="replace") if body else ""
        form_data: dict[str, list[str]] = {}
        json_data: Any = None
        if "application/x-www-form-urlencoded" in content_type and body:
            form_data = urllib.parse.parse_qs(
                body.decode("utf-8"),
                keep_blank_values=True,
                encoding="utf-8",
            )
        elif "application/json" in content_type and body:
            try:
                json_data = json.loads(body_text)
            except json.JSONDecodeError:
                json_data = None

        query_dict = urllib.parse.parse_qs(
            parsed_url.query,
            keep_blank_values=True,
            encoding="utf-8",
        )
        entry = {
            "method": method,
            "path": parsed_url.path,
            "raw_path": self.path,
            "query": query_dict,
            "headers": headers_dict,
            "body_text": body_text,
            "form": form_data,
            "json": json_data,
        }
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            server.requests_log.append(entry)
        return headers_dict, form_data, json_data

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        body = self._read_body()

        # Admin endpoints are never added to requests_log.
        if parsed.path.startswith("/__admin/"):
            self._handle_admin(method, parsed.path, body)
            return

        headers_dict, form_data, _ = self._record_request(method, parsed, body)
        query = urllib.parse.parse_qs(
            parsed.query,
            keep_blank_values=True,
            encoding="utf-8",
        )

        # 115 QR + Passport + Offline endpoints
        if parsed.path == "/api/1.0/web/1.0/token/" and method == "GET":
            self._handle_p115_qr_start()
            return
        if parsed.path == "/get/status/" and method == "GET":
            self._handle_p115_qr_poll()
            return
        if parsed.path.startswith("/app/1.0/") and parsed.path.endswith("/1.0/login/qrcode/") and method == "POST":
            self._handle_p115_qr_exchange(parsed.path, form_data)
            return
        if parsed.path == "/" and query.get("ct") == ["offline"] and query.get("ac") == ["space"] and method == "GET":
            self._handle_p115_space(headers_dict)
            return
        if parsed.path == "/web/lixian/" and query.get("ct") == ["lixian"] and query.get("ac") == ["add_task_urls"] and method == "POST":
            self._handle_p115_add_task_urls(headers_dict, form_data)
            return
        if parsed.path == "/web/lixian/" and query.get("ct") == ["lixian"] and query.get("ac") == ["task_lists"] and method == "POST":
            self._handle_p115_task_lists(headers_dict, form_data)
            return

        # Real-Debrid endpoints (/rest/1.0/...)
        if parsed.path.startswith("/rest/1.0/"):
            self._handle_rd(method, parsed.path, headers_dict, form_data)
            return

        # JavDB endpoints (/v/<code>)
        if parsed.path.startswith("/v/") and method == "GET":
            self._handle_javdb(parsed.path)
            return

        self._send_json(404, {"error": f"unhandled route: {method} {parsed.path}"})

    # ------------------------------------------------------------------
    # Admin endpoints
    # ------------------------------------------------------------------

    def _handle_admin(self, method: str, path: str, body: bytes) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        if path == "/__admin/reset" and method == "POST":
            server.reset_state()
            self._send_json(200, {"ok": True})
            return
        if path == "/__admin/scenario" and method == "POST":
            try:
                patch = json.loads(body.decode("utf-8")) if body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "invalid JSON"})
                return
            if not isinstance(patch, dict):
                self._send_json(400, {"ok": False, "error": "scenario must be an object"})
                return
            with server.state_lock:
                _deep_merge(server.scenario, patch)
                if "p115" in patch and isinstance(patch["p115"], dict):
                    if "add_task_mode" in patch["p115"] and "sign_10004_fired" not in patch["p115"]:
                        server.scenario["p115"]["sign_10004_fired"] = False
                snapshot = copy.deepcopy(server.scenario)
            self._send_json(200, {"ok": True, "scenario": snapshot})
            return
        if path == "/__admin/requests" and method == "GET":
            with server.state_lock:
                reqs = copy.deepcopy(server.requests_log)
            self._send_json(200, {"requests": reqs})
            return
        self._send_json(404, {"ok": False, "error": f"unknown admin route: {method} {path}"})

    # ------------------------------------------------------------------
    # 115 endpoints
    # ------------------------------------------------------------------

    def _sleep_ms(self, delay_ms: int | float | None) -> None:
        if delay_ms and delay_ms > 0:
            time.sleep(float(delay_ms) / 1000.0)

    def _handle_p115_qr_start(self) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            cfg = copy.deepcopy(server.scenario["p115"].get("qr_start"))
            global_delay = server.scenario["p115"].get("delay_ms", 0)
        delay = (cfg or {}).get("delay_ms", global_delay) if isinstance(cfg, dict) else global_delay
        self._sleep_ms(delay)
        if isinstance(cfg, dict) and cfg.get("http_status"):
            self._send_json(int(cfg["http_status"]), {"state": 0, "error": "qr start error"})
            return
        uid = (cfg or {}).get("uid", "e2e-qr-uid-001") if isinstance(cfg, dict) else "e2e-qr-uid-001"
        ts = int((cfg or {}).get("time", 1700000100)) if isinstance(cfg, dict) else 1700000100
        sign = (cfg or {}).get("sign", "e2e-qr-sign-001") if isinstance(cfg, dict) else "e2e-qr-sign-001"
        qrcode = (cfg or {}).get("qrcode", "https://115.com/qr/e2e-001") if isinstance(cfg, dict) else "https://115.com/qr/e2e-001"
        self._send_json(
            200,
            {
                "state": 1,
                "data": {
                    "uid": uid,
                    "time": ts,
                    "sign": sign,
                    "qrcode": qrcode,
                },
            },
        )

    def _handle_p115_qr_poll(self) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            steps = server.scenario["p115"].get("qr_poll_steps", [])
            step: Any = steps.pop(0) if steps else {"status": 2}
            global_delay = server.scenario["p115"].get("delay_ms", 0)

        if isinstance(step, int):
            step = {"status": step}
        elif not isinstance(step, dict):
            step = {"status": 2}

        self._sleep_ms(step.get("delay_ms", global_delay))
        if step.get("http_status"):
            self._send_json(int(step["http_status"]), {"state": 0})
            return
        if step.get("code") == 40199002 or step.get("expired"):
            self._send_json(200, {"state": 0, "code": 40199002})
            return
        self._send_json(200, {"state": 1, "data": {"status": int(step.get("status", 2))}})

    def _handle_p115_qr_exchange(self, path: str, form_data: dict[str, list[str]]) -> None:
        parts = path.strip("/").split("/")
        # /app/1.0/<app>/1.0/login/qrcode/
        url_app = parts[2] if len(parts) >= 3 else ""
        form_app = (form_data.get("app") or [""])[0]
        if not url_app or (form_app and form_app != url_app):
            self._send_json(200, {"state": 0, "code": 40199002, "error": "app mismatch"})
            return

        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            cfg = copy.deepcopy(server.scenario["p115"].get("qr_exchange"))
            global_delay = server.scenario["p115"].get("delay_ms", 0)

        delay = (cfg or {}).get("delay_ms", global_delay) if isinstance(cfg, dict) else global_delay
        self._sleep_ms(delay)
        if isinstance(cfg, dict) and (cfg.get("expired") or cfg.get("code") == 40199002):
            self._send_json(200, {"state": 0, "code": 40199002})
            return
        cookie_obj = copy.deepcopy(DEFAULT_P115_COOKIES)
        if isinstance(cfg, dict) and isinstance(cfg.get("cookie"), dict):
            cookie_obj = copy.deepcopy(cfg["cookie"])
        self._send_json(200, {"state": 1, "data": {"cookie": cookie_obj}})

    def _handle_p115_space(self, headers_dict: dict[str, str]) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            p115_cfg = server.scenario["p115"]
            queue = p115_cfg.get("space_queue", [])
            mode = queue.pop(0) if queue else p115_cfg.get("space_mode", "normal")
            delay = p115_cfg.get("delay_ms", 0)

        self._sleep_ms(delay)
        if not _has_p115_auth_cookies(headers_dict) or mode == "http_302":
            self._send_raw(
                302,
                b"",
                headers={"Location": "https://115.com/?ct=login"},
            )
            return
        if mode == "http_401":
            self._send_raw(401, b"")
            return
        if mode == "err_99":
            self._send_json(200, {"state": False, "errcode": 99, "error_msg": "请重新登录"})
            return
        self._send_json(200, {"state": True, "sign": "e2e_sign_abc", "time": 1700000000})

    def _handle_p115_add_task_urls(
        self,
        headers_dict: dict[str, str],
        form_data: dict[str, list[str]],
    ) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            p115_cfg = server.scenario["p115"]
            queue = p115_cfg.get("add_task_queue", [])
            mode = queue.pop(0) if queue else p115_cfg.get("add_task_mode", "normal")
            delay = p115_cfg.get("delay_ms", 0)
            explicit_items = copy.deepcopy(p115_cfg.get("add_task_items"))
            if mode == "sign_expired_10004_once":
                if not p115_cfg.get("sign_10004_fired"):
                    p115_cfg["sign_10004_fired"] = True
                    effective_mode = "sign_expired_10004"
                else:
                    effective_mode = "normal"
            else:
                effective_mode = mode

        self._sleep_ms(delay)
        if not _has_p115_auth_cookies(headers_dict) or effective_mode == "http_302":
            self._send_raw(
                302,
                b"",
                headers={"Location": "https://115.com/?ct=login"},
            )
            return
        if effective_mode == "http_429":
            self._send_raw(429, b"")
            return
        if effective_mode == "http_401":
            self._send_raw(401, b"")
            return
        if effective_mode == "top_level_10008":
            self._send_json(200, {"state": False, "errcode": 10008, "error_msg": "任务已存在"})
            return
        if effective_mode == "quota_10007":
            self._send_json(200, {"state": False, "errcode": 10007, "error_msg": "quota exceeded"})
            return
        if effective_mode == "sign_expired_10004":
            self._send_json(200, {"state": False, "errcode": 10004, "error_msg": "sign expired"})
            return

        # Collect url[0..N] in index order.
        indexed_urls: list[tuple[int, str]] = []
        for k, vals in form_data.items():
            if k.startswith("url[") and k.endswith("]"):
                idx_str = k[4:-1]
                if idx_str.isdigit():
                    indexed_urls.append((int(idx_str), vals[0] if vals else ""))
        indexed_urls.sort(key=lambda pair: pair[0])

        results: list[dict[str, Any]] = []
        for idx, (_url_idx, uri) in enumerate(indexed_urls):
            digest = hashlib.sha256(uri.encode("utf-8", errors="replace")).hexdigest()[:40]
            if effective_mode == "mixed_item_results":
                if isinstance(explicit_items, list) and idx < len(explicit_items):
                    results.append(explicit_items[idx])
                elif idx == 0:
                    results.append({"state": True, "info_hash": digest, "errcode": 0})
                elif idx == 1:
                    results.append({"state": False, "info_hash": digest, "errcode": 10008, "error_msg": "任务已存在"})
                else:
                    results.append({"state": False, "info_hash": "", "errcode": 911, "error_msg": "captcha required"})
            else:
                results.append({"state": True, "info_hash": digest, "errcode": 0})

        self._send_json(200, {"state": True, "result": results})

    def _handle_p115_task_lists(
        self,
        headers_dict: dict[str, str],
        form_data: dict[str, list[str]],
    ) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            p115_cfg = server.scenario["p115"]
            queue = p115_cfg.get("task_list_queue", [])
            mode = queue.pop(0) if queue else p115_cfg.get("task_list_mode", "normal")
            delay = p115_cfg.get("delay_ms", 0)
            custom_lists = copy.deepcopy(p115_cfg.get("task_lists"))

        self._sleep_ms(delay)
        if not _has_p115_auth_cookies(headers_dict) or mode == "http_302":
            self._send_raw(
                302,
                b"",
                headers={"Location": "https://115.com/?ct=login"},
            )
            return
        if mode == "err_99":
            self._send_json(200, {"state": False, "errcode": 99, "error_msg": "请重新登录"})
            return

        page_raw = (form_data.get("page") or ["1"])[0]
        try:
            page = max(1, int(page_raw))
        except ValueError:
            page = 1

        if isinstance(custom_lists, dict):
            page_key = str(page)
            if page_key in custom_lists and isinstance(custom_lists[page_key], dict):
                self._send_json(200, {"state": True, **custom_lists[page_key]})
                return
            if "tasks" in custom_lists:
                self._send_json(200, {"state": True, **custom_lists})
                return

        if page == 1:
            tasks = copy.deepcopy(DEFAULT_P115_TASKS_PAGE_1)
        elif page == 2:
            tasks = copy.deepcopy(DEFAULT_P115_TASKS_PAGE_2)
        else:
            tasks = []

        total_count = len(DEFAULT_P115_TASKS_PAGE_1) + len(DEFAULT_P115_TASKS_PAGE_2)
        self._send_json(
            200,
            {
                "state": True,
                "page": page,
                "page_count": 2,
                "count": total_count,
                "tasks": tasks,
            },
        )

    # ------------------------------------------------------------------
    # Real-Debrid endpoints (/rest/1.0/...)
    # ------------------------------------------------------------------

    def _rd_authorized(self, headers_dict: dict[str, str]) -> bool:
        for k, v in headers_dict.items():
            if k.lower() == "authorization":
                return v.strip().startswith("Bearer ") and len(v.strip()) > 7
        return False

    def _handle_rd(
        self,
        method: str,
        path: str,
        headers_dict: dict[str, str],
        form_data: dict[str, list[str]],
    ) -> None:
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        sub = path[len("/rest/1.0"):]
        with server.state_lock:
            rd_cfg = server.scenario["rd"]
            delay = rd_cfg.get("delay_ms", 0)
            user_status = int(rd_cfg.get("user_status", 200))
            user_info = copy.deepcopy(rd_cfg.get("user", {}))
            default_mode = rd_cfg.get("mode", "instant_cache")
            retry_after = str(rd_cfg.get("retry_after", "0"))

        self._sleep_ms(delay)

        if not self._rd_authorized(headers_dict):
            self._send_json(401, {"error": "bad_token"})
            return

        if sub == "/user" and method == "GET":
            if user_status == 401:
                self._send_json(401, {"error": "bad_token"})
                return
            if user_status == 429:
                self._send_json(429, {"error": "too_many_requests"}, headers={"Retry-After": retry_after})
                return
            self._send_json(200, user_info)
            return

        if sub == "/torrents" and method == "GET":
            if default_mode == "http_401":
                self._send_json(401, {"error": "bad_token"})
                return
            if default_mode == "http_429":
                self._send_json(429, {"error": "too_many_requests"}, headers={"Retry-After": retry_after})
                return
            items: list[dict[str, Any]] = []
            with server.state_lock:
                rd_cfg = server.scenario["rd"]
                t_modes = rd_cfg.get("torrent_modes") or {}
                pending_polls = int(rd_cfg.get("pending_polls", 1))
                for tid, tor in rd_cfg["torrents"].items():
                    magnet = tor.get("magnet", "")
                    btih_hex = ""
                    m_hex = re.search(r"urn:btih:([a-fA-F0-9]{40})(?=&|$)", magnet, re.IGNORECASE)
                    if m_hex:
                        btih_hex = m_hex.group(1).lower()
                    else:
                        m_b32 = re.search(r"urn:btih:([a-zA-Z2-7]{32})(?=&|$)", magnet, re.IGNORECASE)
                        if m_b32:
                            try:
                                btih_hex = base64.b32decode(m_b32.group(1).upper()).hex().lower()
                            except Exception:
                                btih_hex = ""
                    override_mode = t_modes.get(tid) or t_modes.get("*")
                    tor_mode = override_mode or tor["mode"]
                    if tor_mode == "magnet_error":
                        status, progress, links = "magnet_error", 0, []
                    elif not tor["selected"]:
                        status, progress, links = "waiting_files_selection", 0, []
                    elif tor_mode == "always_pending":
                        status, progress, links = "downloading", 50, []
                    elif tor_mode == "pending_then_completed" and tor["polls_after_select"] <= pending_polls:
                        status, progress, links = "downloading", 45, []
                    else:
                        status, progress, links = "downloaded", 100, [f"https://real-debrid.com/d/{tid}"]
                    items.append({
                        "id": tid,
                        "filename": "SNOS-192.mp4",
                        "hash": btih_hex,
                        "status": status,
                        "progress": progress,
                        "links": links,
                    })
            self._send_json(200, items)
            return

        if sub == "/torrents/addMagnet" and method == "POST":
            if default_mode == "http_401":
                self._send_json(401, {"error": "bad_token"})
                return
            if default_mode == "http_429":
                self._send_json(429, {"error": "too_many_requests"}, headers={"Retry-After": retry_after})
                return
            magnet = (form_data.get("magnet") or [""])[0]
            fail_500 = False
            tid = ""
            with server.state_lock:
                rd_cfg = server.scenario["rd"]
                tor_mode = default_mode
                matched_pat: str | None = None
                for pat, m in (rd_cfg.get("torrent_modes") or {}).items():
                    if pat in magnet:
                        tor_mode = m
                        matched_pat = pat
                        break
                if tor_mode == "fail_once_500":
                    fired = rd_cfg.setdefault("add_magnet_failures_fired", {})
                    key = matched_pat or magnet
                    if not fired.get(key):
                        fired[key] = True
                        fail_500 = True
                    else:
                        tor_mode = default_mode
                if not fail_500:
                    rd_cfg["next_torrent_seq"] += 1
                    tid = f"rd-tor-{rd_cfg['next_torrent_seq']}"
                    rd_cfg["torrents"][tid] = {
                        "id": tid,
                        "magnet": magnet,
                        "mode": tor_mode,
                        "selected": False,
                        "polls_after_select": 0,
                    }
            if fail_500:
                self._send_json(500, {"error": "internal_error"})
                return
            self._send_json(201, {"id": tid, "uri": f"https://api.real-debrid.com/rest/1.0/torrents/info/{tid}"})
            return

        if sub.startswith("/torrents/info/") and method == "GET":
            tid = sub[len("/torrents/info/"):]
            with server.state_lock:
                rd_cfg = server.scenario["rd"]
                tor = rd_cfg["torrents"].get(tid)
                t_modes = rd_cfg.get("torrent_modes") or {}
                override_mode = t_modes.get(tid) or t_modes.get("*")
                pending_polls = int(rd_cfg.get("pending_polls", 1))
            if tor is None:
                # Allow pre-seeded or missing torrent_id checks.
                if override_mode == "pending_then_completed":
                    self._send_json(
                        200,
                        {
                            "id": tid,
                            "filename": "SNOS-192.mp4",
                            "status": "downloaded",
                            "progress": 100,
                            "files": [{"id": 1, "path": "/SNOS-192.mp4", "bytes": 5_000_000_000}],
                            "links": [f"https://real-debrid.com/d/{tid}"],
                        },
                    )
                    return
                self._send_json(404, {"error": "unknown_ressource"})
                return

            tor_mode = override_mode or tor["mode"]
            if tor_mode == "http_401":
                self._send_json(401, {"error": "bad_token"})
                return
            if tor_mode == "http_429":
                self._send_json(429, {"error": "too_many_requests"}, headers={"Retry-After": retry_after})
                return
            if tor_mode == "magnet_error":
                self._send_json(200, {"id": tid, "filename": "broken", "status": "magnet_error", "progress": 0, "files": [], "links": []})
                return
            if tor_mode == "missing_on_check" and tor["selected"]:
                self._send_json(404, {"error": "unknown_ressource"})
                return

            if not tor["selected"]:
                self._send_json(
                    200,
                    {
                        "id": tid,
                        "filename": "SNOS-192.mp4",
                        "status": "waiting_files_selection",
                        "progress": 0,
                        "files": [
                            {"id": 1, "path": "/SNOS-192.mp4", "bytes": 5_000_000_000},
                            {"id": 2, "path": "/readme.txt", "bytes": 1024},
                        ],
                        "links": [],
                    },
                )
                return

            with server.state_lock:
                tor["polls_after_select"] += 1
                polls = tor["polls_after_select"]

            if tor_mode == "always_pending":
                self._send_json(
                    200,
                    {
                        "id": tid,
                        "filename": "SNOS-192.mp4",
                        "status": "downloading",
                        "progress": 50,
                        "files": [{"id": 1, "path": "/SNOS-192.mp4", "bytes": 5_000_000_000}],
                        "links": [],
                    },
                )
                return

            if tor_mode == "pending_then_completed" and polls <= pending_polls:
                self._send_json(
                    200,
                    {
                        "id": tid,
                        "filename": "SNOS-192.mp4",
                        "status": "downloading",
                        "progress": 45,
                        "files": [{"id": 1, "path": "/SNOS-192.mp4", "bytes": 5_000_000_000}],
                        "links": [],
                    },
                )
                return

            self._send_json(
                200,
                {
                    "id": tid,
                    "filename": "SNOS-192.mp4",
                    "status": "downloaded",
                    "progress": 100,
                    "files": [{"id": 1, "path": "/SNOS-192.mp4", "bytes": 5_000_000_000}],
                    "links": [f"https://real-debrid.com/d/{tid}"],
                },
            )
            return

        if sub.startswith("/torrents/selectFiles/") and method == "POST":
            tid = sub[len("/torrents/selectFiles/"):]
            with server.state_lock:
                tor = server.scenario["rd"]["torrents"].get(tid)
                if tor is not None:
                    tor["selected"] = True
            self._send_raw(204, b"")
            return

        if sub == "/unrestrict/link" and method == "POST":
            link = (form_data.get("link") or [""])[0]
            slug = link.rstrip("/").split("/")[-1] or "E2ELINK"
            self._send_json(
                200,
                {
                    "id": f"unr-{slug}",
                    "filename": "SNOS-192.mp4",
                    "filesize": 5_000_000_000,
                    "download": f"https://download.real-debrid.com/e2e/{slug}/SNOS-192.mp4",
                    "streamable": 1,
                },
            )
            return

        if sub.startswith("/torrents/delete/") and method == "DELETE":
            tid = sub[len("/torrents/delete/"):]
            with server.state_lock:
                server.scenario["rd"]["torrents"].pop(tid, None)
            self._send_raw(204, b"")
            return

        self._send_json(404, {"error": f"unknown rd route: {method} {path}"})

    # ------------------------------------------------------------------
    # JavDB endpoints (/v/<code>)
    # ------------------------------------------------------------------

    def _handle_javdb(self, path: str) -> None:
        code = path[len("/v/"):].strip("/") or "SNOS-192"
        server: MockUpstreamServer = self.server  # type: ignore[assignment]
        with server.state_lock:
            jcfg = server.scenario["javdb"]
            route_cfg = copy.deepcopy((jcfg.get("routes") or {}).get(code) or (jcfg.get("routes") or {}).get(path))
            delay = (route_cfg or {}).get("delay_ms", jcfg.get("delay_ms", 0)) if isinstance(route_cfg, dict) else jcfg.get("delay_ms", 0)
            retry_after = str((route_cfg or {}).get("retry_after", jcfg.get("retry_after", "1"))) if isinstance(route_cfg, dict) else str(jcfg.get("retry_after", "1"))
            mode = None
            if isinstance(route_cfg, dict):
                q = route_cfg.get("queue")
                if isinstance(q, list) and q:
                    # Pop from live scenario queue.
                    live_routes = jcfg.get("routes", {})
                    live_route = live_routes.get(code) or live_routes.get(path)
                    if isinstance(live_route, dict) and live_route.get("queue"):
                        mode = live_route["queue"].pop(0)
                if mode is None:
                    mode = route_cfg.get("mode")
            if mode is None:
                gq = jcfg.get("queue")
                if isinstance(gq, list) and gq:
                    mode = gq.pop(0)
            if mode is None:
                mode = jcfg.get("default_mode", "ok")

        self._sleep_ms(delay)
        if mode == "http_403":
            self._send_html(403, "<html><body>Cloudflare challenge</body></html>")
            return
        if mode == "http_429":
            self._send_html(429, "<html><body>Rate limited</body></html>", headers={"Retry-After": retry_after})
            return

        title = (route_cfg or {}).get("title", f"{code} E2E Sample Movie") if isinstance(route_cfg, dict) else f"{code} E2E Sample Movie"
        out_code = (route_cfg or {}).get("code", code.upper()) if isinstance(route_cfg, dict) else code.upper()
        magnets = (route_cfg or {}).get("magnets") if isinstance(route_cfg, dict) else None
        if not isinstance(magnets, list):
            magnets = [
                {
                    "magnet": ALLOWLISTED_MAGNET_1,
                    "name": f"{out_code}-FHD.mp4",
                    "size": "5.67GB, 1個文件",
                    "tags": ["高清", "字幕"],
                    "date": "2026-05-01",
                },
                {
                    "magnet": ALLOWLISTED_MAGNET_2,
                    "name": f"{out_code}-SD.mp4",
                    "size": "1.20GB, 2個文件",
                    "tags": [],
                    "date": "2026-04-30",
                },
            ]
        self._send_html(200, _build_javdb_html(out_code, title, magnets))


def start_server(host: str = "127.0.0.1", port: int = 0) -> MockUpstreamServer:
    return MockUpstreamServer((host, port), MockUpstreamHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E2E mock upstream HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)

    server = start_server(args.host, args.port)
    bound_port = server.server_address[1]

    def _stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    print(f'MOCK_SERVER_READY {json.dumps({"port": bound_port})}', flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
