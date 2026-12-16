"""Offline baseline benchmark suite for JavDB Magnet Workbench (WP-0).

Measures:
  Bench A: HTML UTF-8 decoding + parse_javdb_html (500 x ~150KB realistic HTML)
  Bench B: Sidecar fetch_javdb concurrent throughput (100 URLs @ 20ms loopback)
  Bench C: Sidecar RD throughput (20 rd_send_magnet + 40 rd_check_pending @ loopback)

Uses only Python stdlib and existing project modules; makes zero external network calls.
Run: .venv/Scripts/python.exe scripts/bench_pipeline.py
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from javdb_scraper import parse_javdb_html  # noqa: E402
from sidecar import sidecar as sd  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic ~150KB JavDB HTML generator
# ---------------------------------------------------------------------------

def build_synthetic_javdb_html(code: str = "SNOS-192", magnet_count: int = 20) -> str:
    """Build a ~150KB realistic JavDB detail page with scripts, previews,
    20 magnet items, and trailing recommendation cards."""
    head_scripts = "\n".join(
        f'<script>window.__bench_cfg_{i} = {{"k": "{("x" * 200)}"}};</script>'
        for i in range(15)
    )
    header = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{code} 基準測試作品標題 | JavDB</title>{head_scripts}</head><body>"
        '<section class="section"><div class="container">'
        '<h2 class="title is-4"><strong class="current-title">'
        f"{code} 基準測試作品標題"
        "</strong></h2>"
        '<div class="panel movie-panel-info">'
        '<div class="panel-block first-block"><strong>番號:</strong>'
        f'<span class="value"><a href="/v/{code}">{code}</a></span></div>'
        '<div class="panel-block"><strong>日期:</strong>'
        '<span class="value">2026-05-09</span></div>'
        "</div>"
    )

    # ~95KB middle noise (preview images, comments, inline scripts with fake ids)
    noise_block = (
        '<div class="tile-images preview-images">'
        + "".join(
            f'<a class="tile-item" href="https://example.invalid/img/{i}.jpg">'
            f'<img src="https://example.invalid/thumb/{i}.jpg" alt="preview {i} {"A" * 180}"></a>'
            for i in range(280)
        )
        + "</div>"
        + "<!-- comment noise: id='magnets-content' should be ignored -->"
        + '<script>var fake = "<div id=\\"magnets-content\\"></div>";</script>'
        + "".join(f"<div class='review-item'><p>{'評論內容測試 ' * 20}</p></div>" for _ in range(120))
    )

    prefixes = ["hhd800.com@", "489155.com@", "[javdb.com]", ""]
    sizes = ["5.67GB, 5個文件", "8.12GB, 2個文件", "1.45GB, 1個文件", "12.3GB, 8個文件"]
    tags_pool = [
        '<span class="tag is-info is-small is-light">高清</span><span class="tag is-warning is-small is-light">字幕</span>',
        '<span class="tag is-info is-small is-light">高清</span>',
        '<span class="tag is-small is-light">無碼</span>',
    ]

    magnet_items = []
    for i in range(magnet_count):
        btih = f"{i:04x}" + ("ab12cd34ef567890" * 2) + f"{i:04x}"
        pref = prefixes[i % len(prefixes)]
        sz = sizes[i % len(sizes)]
        t_html = tags_pool[i % len(tags_pool)]
        res = "4K" if i % 5 == 0 else ("1080p" if i % 2 == 0 else "")
        magnet_items.append(
            '<div class="item columns is-desktop">'
            '<div class="magnet-name column is-four-fifths">'
            f'<a href="magnet:?xt=urn:btih:{btih}&dn={code}_{i}">'
            f'<span class="name">{pref}{code}-{res}-part{i:02d}</span>'
            f'<span class="meta">{sz}</span>'
            f'<div class="tags">{t_html}</div>'
            "</a></div>"
            '<div class="date column"><span class="time">2026-05-09</span></div>'
            "</div>"
        )

    magnets_section = '<div id="magnets-content">' + "".join(magnet_items) + "</div>"

    # Trailing recommendation cards (~25KB)
    tail_cards = (
        '<div class="movie-list h cols-4">'
        + "".join(
            f'<div class="item"><a href="/v/REC-{i:03d}" title="推薦作品 {i} {"B" * 120}">'
            f'<div class="video-title">REC-{i:03d} 推薦</div></a></div>'
            for i in range(130)
        )
        + "</div></div></section></body></html>"
    )

    return header + noise_block + magnets_section + tail_cards


# ---------------------------------------------------------------------------
# Bench A: HTML Decode + parse_javdb_html
# ---------------------------------------------------------------------------

def run_bench_a(html_bytes: bytes, iterations: int = 500) -> dict:
    # Warmup
    text = html_bytes.decode("utf-8", errors="replace")
    title, code, magnets = parse_javdb_html(text)
    assert code == "SNOS-192", f"unexpected code: {code!r}"
    assert len(magnets) == 20, f"unexpected magnet count: {len(magnets)}"
    assert "SNOS-192" in title

    t0 = time.perf_counter()
    for _ in range(iterations):
        decoded = html_bytes.decode("utf-8", errors="replace")
        _t, _c, _m = parse_javdb_html(decoded)
    elapsed_s = time.perf_counter() - t0
    elapsed_ms = elapsed_s * 1000.0
    pages_per_sec = iterations / elapsed_s if elapsed_s > 0 else 0.0
    return {
        "iterations": iterations,
        "html_kb": len(html_bytes) / 1024.0,
        "elapsed_ms": elapsed_ms,
        "pages_per_sec": pages_per_sec,
    }


# ---------------------------------------------------------------------------
# Loopback Mock Server for Bench B & Bench C
# ---------------------------------------------------------------------------

class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_bench_handler(html_bytes: bytes):
    state_lock = threading.Lock()
    torrent_seq = [0]
    torrents: dict[str, dict] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002
            return

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(self, status: int, obj: object) -> None:
            body = json.dumps(obj).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path.startswith("/v/"):
                time.sleep(0.02)  # 20ms simulated upstream RTT
                self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
                return

            m = re.match(r"^/rest/1\.0/torrents/info/([^/]+)$", path)
            if m:
                tid = m.group(1)
                if tid.startswith("CHK"):
                    time.sleep(0.02)  # 20ms per rd_check_pending
                    self._send_json(200, {
                        "id": tid,
                        "filename": "SNOS-192.mp4",
                        "status": "downloaded",
                        "progress": 100,
                        "files": [{"id": 1, "path": "SNOS-192.mp4", "bytes": 5_000_000_000, "selected": 1}],
                        "links": [f"https://real-debrid.com/d/{tid}"],
                    })
                    return

                with state_lock:
                    rec = torrents.get(tid)
                if rec is None:
                    self._send_json(404, {"error": "unknown_resource", "error_code": 7})
                    return

                if rec["cached"]:
                    if not rec["selected"]:
                        time.sleep(0.05)  # 50ms simulated cached latency
                        self._send_json(200, {
                            "id": tid,
                            "filename": "SNOS-192.mp4",
                            "status": "waiting_files_selection",
                            "progress": 0,
                            "files": [{"id": 1, "path": "SNOS-192.mp4", "bytes": 5_000_000_000, "selected": 0}],
                            "links": [],
                        })
                    else:
                        self._send_json(200, {
                            "id": tid,
                            "filename": "SNOS-192.mp4",
                            "status": "downloaded",
                            "progress": 100,
                            "files": [{"id": 1, "path": "SNOS-192.mp4", "bytes": 5_000_000_000, "selected": 1}],
                            "links": [f"https://real-debrid.com/d/{tid}"],
                        })
                else:
                    self._send_json(200, {
                        "id": tid,
                        "filename": "SNOS-192.mp4",
                        "status": "downloading",
                        "progress": 42,
                        "files": [{"id": 1, "path": "SNOS-192.mp4", "bytes": 5_000_000_000, "selected": 1}],
                        "links": [],
                    })
                return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            _ = self._read_body()

            if path == "/rest/1.0/torrents/addMagnet":
                with state_lock:
                    torrent_seq[0] += 1
                    idx = torrent_seq[0]
                    tid = f"T{idx:04d}"
                    # 50% cached, 50% uncached
                    torrents[tid] = {"cached": (idx % 2 == 1), "selected": False}
                self._send_json(201, {"id": tid, "uri": f"https://api.real-debrid.com/rest/1.0/torrents/info/{tid}"})
                return

            m = re.match(r"^/rest/1\.0/torrents/selectFiles/([^/]+)$", path)
            if m:
                tid = m.group(1)
                with state_lock:
                    if tid in torrents:
                        torrents[tid]["selected"] = True
                self._send_bytes(204, "application/json", b"")
                return

            if path == "/rest/1.0/unrestrict/link":
                self._send_json(200, {
                    "id": "U1",
                    "filename": "SNOS-192.mp4",
                    "filesize": 5_000_000_000,
                    "download": "https://download.real-debrid.com/d/MOCK/SNOS-192.mp4",
                })
                return

            self._send_json(404, {"error": "not_found"})

    return Handler


# ---------------------------------------------------------------------------
# Pipe-backed Sidecar Daemon Helper
# ---------------------------------------------------------------------------

class _DaemonSession:
    def __init__(self) -> None:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self._in_r = os.fdopen(in_r, "r", encoding="utf-8", buffering=1)
        self._in_w = os.fdopen(in_w, "w", encoding="utf-8", buffering=1)
        self._out_r = os.fdopen(out_r, "r", encoding="utf-8", buffering=1)
        self._out_w = os.fdopen(out_w, "w", encoding="utf-8", buffering=1)
        self._thread = threading.Thread(
            target=sd.run_daemon,
            args=(self._in_r, self._out_w),
            daemon=True,
        )
        self._thread.start()

    def send(self, req: dict) -> None:
        self._in_w.write(json.dumps(req) + "\n")
        self._in_w.flush()

    def send_many(self, reqs: list[dict]) -> None:
        payload = "".join(json.dumps(r) + "\n" for r in reqs)
        self._in_w.write(payload)
        self._in_w.flush()

    def recv(self) -> dict:
        line = self._out_r.readline()
        if not line:
            raise RuntimeError("sidecar stdout closed unexpectedly")
        return json.loads(line)

    def recv_many(self, count: int) -> list[dict]:
        return [self.recv() for _ in range(count)]

    def close(self) -> None:
        try:
            self.send({"cmd": "shutdown", "request_id": "shutdown"})
            self.recv()
        except Exception:
            pass
        for f in (self._in_w, self._out_r, self._in_r, self._out_w):
            try:
                f.close()
            except Exception:
                pass
        self._thread.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Bench B: Sidecar fetch_javdb concurrent throughput
# ---------------------------------------------------------------------------

def run_bench_b(base_url: str, count: int = 100) -> dict:
    old_env = os.environ.get("JAVDB_TEST_JAVDB_BASE")
    os.environ["JAVDB_TEST_JAVDB_BASE"] = base_url
    session = _DaemonSession()
    try:
        session.send({"cmd": "hello", "request_id": "hello", "protocol_version": sd.PROTOCOL_VERSION})
        assert session.recv()["ok"]
        session.send({
            "cmd": "handshake",
            "request_id": "hs",
            "cookies": "_jdb_session=bench; cf_clearance=bench",
        })
        assert session.recv()["ok"]

        reqs = [
            {
                "cmd": "fetch_javdb",
                "request_id": f"f-{i}",
                "url": f"https://javdb.com/v/SNOS-{i:03d}",
                "batch_id": "bench-b",
            }
            for i in range(count)
        ]

        t0 = time.perf_counter()
        session.send_many(reqs)
        resps = session.recv_many(count)
        elapsed_s = time.perf_counter() - t0

        ok_count = sum(1 for r in resps if r.get("ok"))
        assert ok_count == count, f"Bench B failed responses: {count - ok_count}"
        return {
            "count": count,
            "elapsed_ms": elapsed_s * 1000.0,
            "urls_per_sec": count / elapsed_s if elapsed_s > 0 else 0.0,
        }
    finally:
        session.close()
        if old_env is None:
            os.environ.pop("JAVDB_TEST_JAVDB_BASE", None)
        else:
            os.environ["JAVDB_TEST_JAVDB_BASE"] = old_env


# ---------------------------------------------------------------------------
# Bench C: Sidecar RD throughput (rd_send_magnet + rd_check_pending)
# ---------------------------------------------------------------------------

def run_bench_c(base_url: str, send_count: int = 20, check_count: int = 40) -> dict:
    old_env = os.environ.get("JAVDB_TEST_RD_API_BASE")
    os.environ["JAVDB_TEST_RD_API_BASE"] = f"{base_url}/rest/1.0"
    session = _DaemonSession()
    try:
        session.send({"cmd": "hello", "request_id": "hello", "protocol_version": sd.PROTOCOL_VERSION})
        assert session.recv()["ok"]
        session.send({"cmd": "handshake", "request_id": "hs", "cookies": ""})
        assert session.recv()["ok"]
        session.send({"cmd": "rd_set_token", "request_id": "tok", "token": "benchrdtoken123456"})
        assert session.recv()["ok"]

        magnets = [
            f"magnet:?xt=urn:btih:{i:04x}" + ("0123456789abcdef" * 2) + f"{i:04x}&dn=SNOS-192"
            for i in range(send_count)
        ]
        session.send({"cmd": "register_magnets", "request_id": "reg", "magnets": magnets})
        reg_resp = session.recv()
        assert reg_resp["ok"], f"register_magnets failed: {reg_resp}"
        handles = [item["handle_id"] for item in reg_resp["registered"]]
        assert len(handles) == send_count

        send_reqs = [
            {
                "cmd": "rd_send_magnet",
                "request_id": f"rs-{i}",
                "handle_id": hid,
                "cache_wait": 2,
            }
            for i, hid in enumerate(handles)
        ]
        t0 = time.perf_counter()
        session.send_many(send_reqs)
        send_resps = session.recv_many(send_count)
        send_s = time.perf_counter() - t0
        assert all(r.get("ok") for r in send_resps), f"rd_send_magnet error: {[r for r in send_resps if not r.get('ok')][:2]}"

        completed = sum(1 for r in send_resps if r["status"] == "completed")
        pending = sum(1 for r in send_resps if r["status"] == "pending")

        check_reqs = [
            {
                "cmd": "rd_check_pending",
                "request_id": f"rc-{i}",
                "torrent_id": f"CHK{i:04d}",
            }
            for i in range(check_count)
        ]
        t1 = time.perf_counter()
        session.send_many(check_reqs)
        check_resps = session.recv_many(check_count)
        check_s = time.perf_counter() - t1
        assert all(r.get("ok") for r in check_resps), f"rd_check_pending error: {[r for r in check_resps if not r.get('ok')][:2]}"

        return {
            "send_count": send_count,
            "send_completed": completed,
            "send_pending": pending,
            "send_ms": send_s * 1000.0,
            "send_items_per_sec": send_count / send_s if send_s > 0 else 0.0,
            "check_count": check_count,
            "check_ms": check_s * 1000.0,
            "check_items_per_sec": check_count / check_s if check_s > 0 else 0.0,
        }
    finally:
        session.close()
        if old_env is None:
            os.environ.pop("JAVDB_TEST_RD_API_BASE", None)
        else:
            os.environ["JAVDB_TEST_RD_API_BASE"] = old_env


def main() -> int:
    html = build_synthetic_javdb_html()
    html_bytes = html.encode("utf-8")

    bench_a = run_bench_a(html_bytes, iterations=500)
    print(
        f"[Bench A] HTML decode + parse_javdb_html: "
        f"{bench_a['iterations']} pages ({bench_a['html_kb']:.1f} KB/page) "
        f"in {bench_a['elapsed_ms']:.1f} ms ({bench_a['pages_per_sec']:.1f} pages/sec)"
    )

    handler = _make_bench_handler(html_bytes)
    server = _ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        bench_b = run_bench_b(base_url, count=100)
        print(
            f"[Bench B] Sidecar fetch_javdb (100 URLs @ 20ms loopback): "
            f"{bench_b['elapsed_ms']:.1f} ms ({bench_b['urls_per_sec']:.1f} URLs/sec)"
        )

        bench_c = run_bench_c(base_url, send_count=20, check_count=40)
        print(
            f"[Bench C1] Sidecar rd_send_magnet ({bench_c['send_count']} items, "
            f"{bench_c['send_completed']} cached / {bench_c['send_pending']} pending, cache_wait=2s): "
            f"{bench_c['send_ms']:.1f} ms ({bench_c['send_items_per_sec']:.2f} items/sec)"
        )
        print(
            f"[Bench C2] Sidecar rd_check_pending ({bench_c['check_count']} items @ 20ms loopback): "
            f"{bench_c['check_ms']:.1f} ms ({bench_c['check_items_per_sec']:.2f} items/sec)"
        )
    finally:
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=2.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
