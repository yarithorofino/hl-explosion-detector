#!/usr/bin/env python3
"""El User-Agent de los POST no es el de Python. Sin red y sin secretos."""
import io
import json
import os
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from seg_guard import hl_public
from seg_guard.decide import empty_memory
from seg_guard.watch import handle, post_alert, post_wt
from seg_live import hl
from seg_live.http import USER_AGENT
from seg_live.pair_probe import post_exit
from seg_live.run import post_webhook


class Resp(io.BytesIO):
    def __init__(self, payload, status=200):
        super().__init__(payload)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _ua(req):
    return req.get_header("User-agent")


def _assert_agent(test, req):
    agent = _ua(req)
    test.assertTrue(agent)
    test.assertNotIn("Python-urllib", agent)
    test.assertEqual(agent, USER_AGENT)


class UserAgentTests(unittest.TestCase):
    def setUp(self):
        self._env = {
            "WT_WEBHOOK_URL": os.environ.get("WT_WEBHOOK_URL"),
            "WT_WEBHOOK_URLS": os.environ.get("WT_WEBHOOK_URLS"),
            "COPY_HL_WEBHOOK_URL": os.environ.get("COPY_HL_WEBHOOK_URL"),
            "COPYHL_WEBHOOK_TOKEN": os.environ.get("COPYHL_WEBHOOK_TOKEN"),
        }
        os.environ["WT_WEBHOOK_URL"] = "http://example.test/hook"
        os.environ.pop("WT_WEBHOOK_URLS", None)
        os.environ["COPY_HL_WEBHOOK_URL"] = "http://example.test/aviso"
        os.environ["COPYHL_WEBHOOK_TOKEN"] = "token-de-prueba"

    def tearDown(self):
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _capture(self, call):
        seen = []

        def fake(req, timeout=20):
            seen.append(req)
            return Resp(b"{}")

        with patch("urllib.request.urlopen", fake):
            call()
        self.assertTrue(seen)
        for req in seen:
            _assert_agent(self, req)
        return seen

    def test_live_webhook_sends_the_agent(self):
        self._capture(lambda: post_webhook({"code": "x"}, "BTC"))

    def test_guard_close_sends_the_agent(self):
        self._capture(lambda: post_wt("BTC", {"code": "x", "reduceOnly": True}))

    def test_guard_alert_sends_the_agent(self):
        self._capture(lambda: post_alert({"source": "seg_guard", "type": "guard_down"}))

    def test_pair_probe_sends_the_agent(self):
        self._capture(lambda: post_exit("http://example.test/hook", {"code": "x", "reduceOnly": True}))

    def test_hyperliquid_readers_send_the_agent(self):
        seen = []

        def fake(req, timeout=30):
            seen.append(req)
            return Resp(b'{"universe":[]}')

        with patch("urllib.request.urlopen", fake):
            hl.post({"type": "meta"})
            hl_public.post({"type": "meta"})
        self.assertGreaterEqual(len(seen), 2)
        for req in seen:
            _assert_agent(self, req)

    def test_cloudflare_403_is_a_send_failure(self):
        def fake(req, timeout=20):
            _assert_agent(self, req)
            raise urllib.error.HTTPError(
                "http://example.test/hook", 403, "Forbidden", {}, io.BytesIO(b"error code: 1010"),
            )

        with patch("urllib.request.urlopen", fake):
            with self.assertRaises(RuntimeError) as live:
                post_webhook({"code": "x"}, "BTC")
            with self.assertRaises(RuntimeError) as guard:
                post_wt("BTC", {"code": "x"})
        self.assertEqual(str(live.exception), "HTTP 403")
        self.assertEqual(str(guard.exception), "HTTP 403")

    def test_guard_notifies_sl_close_failed_on_403(self):
        alerts = []
        action = {
            "kind": "close",
            "coin": "BTC",
            "side": "short",
            "size": 1.0,
            "entryPx": 100.0,
            "sl": 104.0,
            "mark": 110.0,
            "liquidationPx": None,
            "event_id": "seg_v1:prueba:BTC:1",
        }
        with patch("seg_guard.watch.post_wt", side_effect=RuntimeError("HTTP 403")), \
                patch("seg_guard.watch.post_alert", side_effect=lambda ev: alerts.append(ev) or "bloqueo_403"), \
                patch("seg_guard.watch.append_event"), \
                patch("seg_guard.watch.save_memory"), \
                patch("seg_guard.watch._pair_cfg", return_value={"include_pair": False}):
            handle(
                [action], empty_memory(), dry_run=False,
                codes={"BTC": {"exit_short": "codigo-de-prueba"}}, now=0,
            )
        self.assertEqual(alerts[0]["type"], "sl_close_failed")
        self.assertNotIn("codigo-de-prueba", json.dumps(alerts[0]))


if __name__ == "__main__":
    unittest.main()
