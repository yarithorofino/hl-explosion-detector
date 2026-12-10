#!/usr/bin/env python3
"""Paper copy_hl against the real engine. No network and no webhook token."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "copy_hl"))
os.environ.pop("COPYHL_WEBHOOK_TOKEN", None)
os.environ.pop("COPY_HL_WEBHOOK_URL", None)
os.environ["COPY_HL_BASE"] = tempfile.mkdtemp(prefix="copyhl-")

import copy_hl_live as L  # noqa: E402


def bars(n, close0=100.0, close1=None):
    rows = []
    for i in range(n):
        c = close0 if close1 is None else close0 + (close1 - close0) * i / max(1, n - 1)
        rows.append((i, c, c + 1, c - 1, c))
    return rows


class CopyHlTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="copyhl-")
        os.environ["COPY_HL_BASE"] = self.base
        os.environ.pop("COPYHL_WEBHOOK_TOKEN", None)
        os.environ.pop("COPY_HL_WEBHOOK_URL", None)
        L.bind_paths()
        L.ST = L.load_state()
        L.MIDS.clear()
        L.HB["events"] = 0

    def test_public_endpoints_only(self):
        text = Path(L.__file__).read_text(encoding="utf-8")
        self.assertIn("https://api.hyperliquid.xyz/info", text)
        self.assertIn("wss://api.hyperliquid.xyz/ws", text)
        self.assertNotIn("/exchange", text)
        self.assertNotIn("X-Copyhl-Signature", text)
        self.assertNotIn("signing_secret", text)
        self.assertNotIn("private_key", text.lower())
        self.assertEqual(L.SKIP_COINS, {"GRIFAAIN", "SLERF"})
        self.assertIn("SLERF", L.MEMESET)
        self.assertNotIn("SLERF", {c for c in L.MEMES if c not in L.SKIP_COINS})

    def test_gap_once(self):
        old = L.now_ms() - 45 * 60 * 1000
        Path(L.HEART).write_text(json.dumps({"now": old, "started": old}), encoding="utf-8")
        ev = L.maybe_gap()
        self.assertEqual(ev["type"], "copy_hl_engine_gap")
        self.assertGreaterEqual(ev["gap_sec"], 30 * 60)
        self.assertIsNone(L.maybe_gap())
        lines = Path(L.OUTBOX).read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["post_status"], "outbox_only")

    def test_no_gap_when_fresh(self):
        Path(L.HEART).write_text(json.dumps({"now": L.now_ms() - 60 * 1000}), encoding="utf-8")
        self.assertIsNone(L.maybe_gap())

    def test_filtrado_open_rr_and_pump_block(self):
        L.MIDS["DOGE"] = 100.0
        sig = 1_700_000_000_000
        with mock.patch.object(L, "candles_1h", return_value=bars(60)):
            L.filtrado_try_open("DOGE", 1, sig, ["0xaaa", "0xbbb"])
        pos = L.ST["filtrado"]["DOGE"]
        self.assertEqual(pos["side"], 1)
        self.assertLess(pos["sl"], pos["entry"])
        self.assertLess(pos["entry"], pos["tp1"])
        self.assertLess(pos["tp1"], pos["tp2"])
        self.assertEqual(pos["conf"], 5)
        self.assertAlmostEqual((pos["tp1"] - pos["entry"]) / pos["R"], L.TP1_R)
        with mock.patch.object(L, "candles_1h", return_value=bars(60)):
            L.filtrado_try_open("DOGE", 1, sig, ["0xaaa", "0xbbb"])
        lines = Path(L.OUTBOX).read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        L.ST["filtrado"].pop("DOGE")
        with mock.patch.object(L, "candles_1h", return_value=bars(60, 10.0, 30.0)):
            L.filtrado_try_open("DOGE", -1, sig + 1, ["0xaaa", "0xbbb"])
        self.assertNotIn("DOGE", L.ST["filtrado"])

    def test_espejo_ignores_inherited_then_mirrors_flip(self):
        w = L.CFG["espejo_wallets"][0]
        L.MIDS["WIF"] = 2.0
        L.apply_snapshot(w, {"WIF": 5.0}, 1000, "init")
        self.assertNotIn(f"{w}|WIF", L.ST["espejo"])
        self.assertIn(w, L.ST["seen_wallet"])
        L.apply_snapshot(w, {"WIF": -3.0}, 2000, "ws")
        pos = L.ST["espejo"][f"{w}|WIF"]
        self.assertEqual(pos["side"], -1)
        self.assertEqual(pos["size"], L.ESPEJO_NOTIONAL / pos["entry"])
        L.apply_snapshot(w, {"WIF": -3.0}, 3000, "ws")
        types = [json.loads(ln)["payload"]["type"] for ln in Path(L.OUTBOX).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(types.count("copy_hl_espejo_fill"), 1)

    def test_confidence(self):
        fin = L.CFG["finalists"][0]
        self.assertEqual(L.conf(2, ["0xnot"]), 5)
        self.assertEqual(L.conf(3, [fin]), 8)
        self.assertEqual(L.conf(4, [fin]), 9)

    def test_webhook_without_token_is_outbox_only(self):
        self.assertFalse(L._webhook_on())
        self.assertEqual(L.post({"type": "copy_hl_engine_gap", "event_id": "x"}), "outbox_only")


if __name__ == "__main__":
    unittest.main()
