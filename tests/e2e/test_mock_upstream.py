"""Unit and integration tests for loopback test hooks and mock_upstream.py."""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import javdb_scraper  # noqa: E402
import p115  # noqa: E402
import realdebrid  # noqa: E402
from sidecar import sidecar as sd  # noqa: E402
from tests.e2e import mock_upstream  # noqa: E402


class LoopbackUrlValidatorTests(unittest.TestCase):
    VALID_URLS = [
        "http://127.0.0.1:8080",
        "http://127.0.0.1:54321/",
        "http://127.0.0.1:5000/rest/1.0",
        "http://localhost:9000",
        "http://LOCALHOST:9000/rest/1.0",
    ]
    INVALID_URLS = [
        "",
        "   ",
        "https://127.0.0.1:8080",
        "https://localhost:8080/rest/1.0",
        "http://127.0.0.1",
        "http://localhost",
        "http://127.0.0.1:0",
        "http://127.0.0.1:70000",
        "http://127.0.0.2:8080",
        "http://0.0.0.0:8080",
        "http://example.com:8080",
        "http://127.0.0.1.evil.com:8080",
        "http://user:pass@127.0.0.1:8080",
        "http://127.0.0.1@evil.com:8080",
        "http://127.0.0.1:8080?x=1",
        "http://127.0.0.1:8080#frag",
        "http://127.0.0.1:8080/../escape",
        "http://127.0.0.1:8080\\@evil.com",
        "http://127.0.0.1:8080\r\nX-Inject: 1",
    ]

    def test_realdebrid_loopback_validator(self):
        for url in self.VALID_URLS:
            self.assertTrue(realdebrid._is_loopback_http_url(url), f"expected valid: {url!r}")
        for url in self.INVALID_URLS:
            self.assertFalse(realdebrid._is_loopback_http_url(url), f"expected invalid: {url!r}")

    def test_javdb_scraper_loopback_validator(self):
        for url in self.VALID_URLS:
            self.assertTrue(javdb_scraper._is_loopback_http_url(url), f"expected valid: {url!r}")
        for url in self.INVALID_URLS:
            self.assertFalse(javdb_scraper._is_loopback_http_url(url), f"expected invalid: {url!r}")

    def test_p115_loopback_validator(self):
        for url in self.VALID_URLS:
            self.assertTrue(p115._is_loopback_http_url(url), f"expected valid: {url!r}")
        for url in self.INVALID_URLS:
            self.assertFalse(p115._is_loopback_http_url(url), f"expected invalid: {url!r}")
        with mock.patch.dict(os.environ, {"JAVDB_TEST_P115_OFFLINE_BASE": "https://evil.com:8080"}):
            self.assertEqual(
                p115._resolve_p115_base("JAVDB_TEST_P115_OFFLINE_BASE", p115.OFFLINE_API_BASE),
                p115.OFFLINE_API_BASE,
            )

    def test_resolve_rd_api_base_rejects_non_loopback(self):
        with mock.patch.dict(os.environ, {"JAVDB_TEST_RD_API_BASE": "https://evil.com:8080/rest/1.0"}):
            self.assertEqual(realdebrid._resolve_rd_api_base(), realdebrid.API_BASE)
        with mock.patch.dict(os.environ, {"JAVDB_TEST_RD_API_BASE": "http://127.0.0.1:51234/rest/1.0/"}):
            self.assertEqual(realdebrid._resolve_rd_api_base(), "http://127.0.0.1:51234/rest/1.0")

    def test_resolve_javdb_transport_url_preserves_path_and_query(self):
        orig = "https://javdb.com/v/SNOS-192?locale=zh"
        with mock.patch.dict(os.environ, {"JAVDB_TEST_JAVDB_BASE": "https://evil.com:8080"}):
            self.assertEqual(javdb_scraper._resolve_javdb_transport_url(orig), orig)
        with mock.patch.dict(os.environ, {"JAVDB_TEST_JAVDB_BASE": "http://127.0.0.1:51234"}):
            self.assertEqual(
                javdb_scraper._resolve_javdb_transport_url(orig),
                "http://127.0.0.1:51234/v/SNOS-192?locale=zh",
            )


class MockUpstreamIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = mock_upstream.start_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2.0)

    def setUp(self):
        r = requests.post(f"{self.base}/__admin/reset", timeout=5)
        self.assertEqual(r.status_code, 200)

    def test_javdb_scraper_and_sidecar_preserve_original_url_and_keep_validation(self):
        state = sd.DaemonState()
        state.handshake_done = True
        state.cookies = {"_jdb_session": "e2e_jdb_session", "cf_clearance": "e2e_cf_clearance"}

        with mock.patch.dict(os.environ, {"JAVDB_TEST_JAVDB_BASE": self.base}):
            # Validation MUST still reject non-javdb.com and http:// URLs.
            bad_host = sd.cmd_fetch_javdb(state, {
                "cmd": "fetch_javdb",
                "request_id": "r-1",
                "url": "https://evil.com/v/SNOS-192",
                "batch_id": "b-1",
            })
            self.assertFalse(bad_host["ok"])
            self.assertEqual(bad_host["error"]["code"], "bad_request")

            bad_scheme = sd.cmd_fetch_javdb(state, {
                "cmd": "fetch_javdb",
                "request_id": "r-2",
                "url": "http://javdb.com/v/SNOS-192",
                "batch_id": "b-1",
            })
            self.assertFalse(bad_scheme["ok"])
            self.assertEqual(bad_scheme["error"]["code"], "bad_request")

            # Valid JavDB URL hits loopback mock server via real create_session() (curl_cffi)
            # and preserves original https://javdb.com/... URL in response.
            ok_resp = sd.cmd_fetch_javdb(state, {
                "cmd": "fetch_javdb",
                "request_id": "r-3",
                "url": "https://javdb.com/v/SNOS-192",
                "batch_id": "b-1",
            })
            self.assertTrue(ok_resp["ok"], f"unexpected error: {ok_resp}")
            self.assertEqual(ok_resp["result"]["url"], "https://javdb.com/v/SNOS-192")
            self.assertEqual(ok_resp["result"]["code"], "SNOS-192")
            self.assertGreaterEqual(ok_resp["result"]["magnet_count"], 2)

            # Verify 403 cloudflare_block and 429 Retry-After work too.
            requests.post(
                f"{self.base}/__admin/scenario",
                json={"javdb": {"routes": {"CF-403": {"mode": "http_403"}, "RL-429": {"mode": "http_429", "retry_after": "2"}}}},
                timeout=5,
            )
            cf_resp = sd.cmd_fetch_javdb(state, {
                "cmd": "fetch_javdb",
                "request_id": "r-4",
                "url": "https://javdb.com/v/CF-403",
                "batch_id": "b-1",
            })
            self.assertFalse(cf_resp["ok"])
            self.assertEqual(cf_resp["error"]["code"], "cloudflare_block")

            rl_resp = sd.cmd_fetch_javdb(state, {
                "cmd": "fetch_javdb",
                "request_id": "r-5",
                "url": "https://javdb.com/v/RL-429",
                "batch_id": "b-1",
            })
            self.assertFalse(rl_resp["ok"])
            self.assertEqual(rl_resp["error"]["code"], "network")
            self.assertIn("Retry-After: 2s", rl_resp["error"]["message"])

    def test_realdebrid_loopback_keepalive_and_pending_flow(self):
        shared_session = requests.Session()
        try:
            with mock.patch.dict(os.environ, {"JAVDB_TEST_RD_API_BASE": f"{self.base}/rest/1.0"}):
                rd = realdebrid.RealDebrid("tok-xyz", session=shared_session)
                u = rd.user()
                self.assertEqual(u["username"], "e2e_rd_user")

                # Instant cache hit
                out = rd.process_magnet(mock_upstream.ALLOWLISTED_MAGNET_1, cache_wait=5)
                self.assertEqual(out["status"], "completed")
                self.assertEqual(len(out["links"]), 1)
                self.assertIn("download.real-debrid.com", out["links"][0]["download"])

                # Pending -> completed on check_torrent
                requests.post(
                    f"{self.base}/__admin/scenario",
                    json={"rd": {"mode": "pending_then_completed"}},
                    timeout=5,
                )
                pend = rd.process_magnet(mock_upstream.ALLOWLISTED_MAGNET_2, cache_wait=0.2)
                self.assertEqual(pend["status"], "pending")
                self.assertTrue(pend["files_selected"])
                chk = rd.check_torrent(pend["torrent_id"])
                self.assertEqual(chk["status"], "completed")
        finally:
            shared_session.close()

    def test_p115_mock_endpoints_utf8_form_and_scenarios(self):
        # Test UTF-8 form decoding on add_task_urls with CJK/emoji
        ed2k_uri = "ed2k://|file|白豚_👑.mp4|1024|0123456789abcdef0123456789abcdef|/"
        headers = {"Cookie": "UID=12345678_A1; CID=c1; SEID=s1; KID=k1"}

        # 1. QR flow
        qr = requests.get(f"{self.base}/api/1.0/web/1.0/token/", timeout=5).json()
        self.assertEqual(qr["state"], 1)
        requests.post(
            f"{self.base}/__admin/scenario",
            json={"p115": {"qr_poll_steps": [0, 1, 2]}},
            timeout=5,
        )
        self.assertEqual(requests.get(f"{self.base}/get/status/", timeout=5).json()["data"]["status"], 0)
        self.assertEqual(requests.get(f"{self.base}/get/status/", timeout=5).json()["data"]["status"], 1)
        self.assertEqual(requests.get(f"{self.base}/get/status/", timeout=5).json()["data"]["status"], 2)

        ex = requests.post(
            f"{self.base}/app/1.0/tv/1.0/login/qrcode/",
            data={"account": qr["data"]["uid"], "app": "tv"},
            timeout=5,
        ).json()
        self.assertEqual(ex["state"], 1)
        self.assertIn("UID", ex["data"]["cookie"])

        # 2. add_task_urls UTF-8 form & request log verification
        add_resp = requests.post(
            f"{self.base}/web/lixian/?ct=lixian&ac=add_task_urls",
            headers=headers,
            data={"uid": "12345678", "sign": "s", "time": "1700000000", "wp_path_id": "9988", "url[0]": ed2k_uri},
            timeout=5,
        )
        self.assertEqual(add_resp.status_code, 200)
        self.assertTrue(add_resp.json()["result"][0]["state"])

        reqs = requests.get(f"{self.base}/__admin/requests", timeout=5).json()["requests"]
        add_req = [r for r in reqs if r["path"] == "/web/lixian/" and r["query"].get("ac") == ["add_task_urls"]][-1]
        self.assertEqual(add_req["form"]["wp_path_id"], ["9988"])
        self.assertEqual(add_req["form"]["url[0]"], [ed2k_uri])

        # 3. 302 auth expired, top-level 10008, sign 10004 once, task_lists
        requests.post(
            f"{self.base}/__admin/scenario",
            json={"p115": {"add_task_mode": "top_level_10008"}},
            timeout=5,
        )
        r10008 = requests.post(
            f"{self.base}/web/lixian/?ct=lixian&ac=add_task_urls",
            headers=headers,
            data={"url[0]": ed2k_uri},
            timeout=5,
        ).json()
        self.assertEqual(r10008["errcode"], 10008)

        requests.post(
            f"{self.base}/__admin/scenario",
            json={"p115": {"add_task_mode": "http_302"}},
            timeout=5,
        )
        r302 = requests.post(
            f"{self.base}/web/lixian/?ct=lixian&ac=add_task_urls",
            headers=headers,
            data={"url[0]": ed2k_uri},
            allow_redirects=False,
            timeout=5,
        )
        self.assertEqual(r302.status_code, 302)

        tl = requests.post(
            f"{self.base}/web/lixian/?ct=lixian&ac=task_lists",
            headers=headers,
            data={"page": "1"},
            timeout=5,
        ).json()
        self.assertEqual(tl["page"], 1)
        self.assertEqual(tl["page_count"], 2)
        self.assertTrue(any(t["info_hash"] == "" for t in tl["tasks"]))

    def test_p115_client_end_to_end_via_loopback_env_vars(self):
        env_vars = {
            "JAVDB_TEST_P115_QRCODE_BASE": self.base,
            "JAVDB_TEST_P115_PASSPORT_BASE": self.base,
            "JAVDB_TEST_P115_OFFLINE_BASE": self.base,
        }
        with mock.patch.dict(os.environ, env_vars):
            requests.post(
                f"{self.base}/__admin/scenario",
                json={"p115": {"qr_poll_steps": [0, 1, 2], "add_task_mode": "sign_expired_10004_once"}},
                timeout=5,
            )
            client = p115.P115Client()
            try:
                qr = client.qr_start()
                self.assertEqual(client.qr_poll(qr["uid"], qr["time"], qr["sign"])["status"], "waiting")
                self.assertEqual(client.qr_poll(qr["uid"], qr["time"], qr["sign"])["status"], "scanned")
                self.assertEqual(client.qr_poll(qr["uid"], qr["time"], qr["sign"])["status"], "confirmed")
                ex = client.qr_exchange(qr["uid"], "tv")
                parsed = p115.parse_and_validate_p115_cookies(ex["cookie_header"])
                self.assertIsNotNone(parsed)
                cookie_dict, _ = parsed
            finally:
                client.close()

            authed = p115.P115Client(cookies=cookie_dict)
            try:
                sess = authed.check_session()
                self.assertTrue(sess["valid"])

                ed2k_uri = "ed2k://|file|白豚_👑.mp4|1024|0123456789abcdef0123456789abcdef|/"
                res = authed.add_offline_urls([("e-1", ed2k_uri)], wp_path_id="12345")
                self.assertEqual(res["results"][0]["status"], "added")

                tl = authed.task_list(page=1)
                self.assertEqual(tl["page"], 1)
                self.assertEqual(tl["page_count"], 2)

                requests.post(
                    f"{self.base}/__admin/scenario",
                    json={"p115": {"add_task_mode": "http_302"}},
                    timeout=5,
                )
                with self.assertRaises(p115.P115Error) as cm:
                    authed.add_offline_urls([("e-1", ed2k_uri)])
                self.assertEqual(cm.exception.code, "p115_auth_expired")
            finally:
                authed.close()


if __name__ == "__main__":
    unittest.main()
