#!/usr/bin/env python3
"""Paper copy_hl. No network and no webhook token."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "copy_hl"))
os.environ.pop("COPYHL_WEBHOOK_TOKEN", None)
os.environ["COPY_HL_BASE"] = tempfile.mkdtemp(prefix="copyhl-")

import copy_hl_live as L  # noqa: E402


def candles(n, start=100.0, step=0.0):
    rows = []
    px = start
    for i in range(n):
        px = start + step * i
        rows.append({"t": i, "T": i, "o": px, "h": px + 1, "l": px - 1, "c": px})
    return rows


class CopyHlTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="copyhl-")
        os.environ["COPY_HL_BASE"] = self.base
        os.environ.pop("COPYHL_WEBHOOK_TOKEN", None)

    def test_info_endpoint_only(self):
        text = Path(L.__file__).read_text(encoding="utf-8")
        self.assertIn("https://api.hyperliquid.xyz/info", text)
        self.assertIn("wss://api.hyperliquid.xyz/ws", text)
        self.assertNotIn("/exchange", text)
        self.assertNotIn("X-Copyhl-Signature", text)
        self.assertNotIn("private_key", text.lower())
        with self.assertRaises(RuntimeError):
            L.hl({"type": "order", "orders": []})

    def test_gap_once(self):
        st = L.empty_state()
        old = L.now_ms() - 45 * 60 * 1000
        Path(self.base, "heartbeat.json").write_text(json.dumps({"ts": old, "at_madrid": "x"}), encoding="utf-8")
        ev = L.maybe_gap(st)
        self.assertEqual(ev["type"], "copy_hl_engine_gap")
        self.assertGreaterEqual(ev["gap_sec"], 30 * 60)
        self.assertIsNone(L.maybe_gap(st))
        outbox = Path(self.base, "outbox", "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(outbox), 1)

    def test_no_gap_when_fresh(self):
        st = L.empty_state()
        Path(self.base, "heartbeat.json").write_text(
            json.dumps({"ts": L.now_ms() - 60 * 1000}), encoding="utf-8",
        )
        self.assertIsNone(L.maybe_gap(st))

    def test_filtrado_opens_on_cross_and_not_again(self):
        st = L.empty_state()
        st["cons"]["DOGE|1"] = ["0xaaa"]
        wallets = ["0xaaa", "0xbbb"]
        cache = {"DOGE": (L.now_ms(), candles(20, 100, 0))}
        mids = {"DOGE": "100"}
        cons = L.recompute_cons({"snap": {"0xaaa": {"DOGE": 10}, "0xbbb": {"DOGE": 4}}}, ["0xaaa", "0xbbb"])
        # recompute uses the snaps passed via st-like dict. Build it on st.
        st["snap"] = {"0xaaa": {"DOGE": 10}, "0xbbb": {"DOGE": 4}}
        cons = L.recompute_cons(st, ["0xaaa", "0xbbb"])
        self.assertEqual(cons["DOGE|1"], ["0xaaa", "0xbbb"])
        L.sync_filtrado(st, cons, mids, set(), cache)
        self.assertIn("DOGE", st["filtrado"])
        self.assertEqual(st["filtrado"]["DOGE"]["side"], 1)
        self.assertGreater(st["filtrado"]["DOGE"]["sl"], 0)
        self.assertLess(st["filtrado"]["DOGE"]["sl"], 100)
        # Same consensus must not open a second time.
        L.sync_filtrado(st, cons, mids, set(), cache)
        lines = Path(self.base, "events", "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
        opens = [json.loads(x) for x in lines if '"copy_hl_filtrado_open"' in x]
        self.assertEqual(len(opens), 1)
        self.assertEqual(len(wallets), 2)

    def test_missing_price_keeps_the_edge(self):
        st = L.empty_state()
        st["snap"] = {"0xaaa": {"DOGE": 1}, "0xbbb": {"DOGE": 1}}
        cons = L.recompute_cons(st, ["0xaaa", "0xbbb"])
        L.sync_filtrado(st, cons, {}, set(), {"DOGE": (L.now_ms(), candles(20))})
        self.assertNotIn("DOGE", st["filtrado"])
        self.assertEqual(st["cons"]["DOGE|1"], [])

    def test_espejo_flip_once(self):
        st = L.empty_state()
        st["snap"] = {"0xabc": {"WIF": 5}}
        L.apply_wallet_positions(
            st, "0xabc", {"WIF": -3}, {"WIF": "2"}, set(), [], ["0xabc"], {},
        )
        self.assertEqual(st["espejo"]["0xabc|WIF"]["side"], -1)
        L.apply_wallet_positions(
            st, "0xabc", {"WIF": -3}, {"WIF": "2"}, set(), [], ["0xabc"], {},
        )
        lines = Path(self.base, "events", "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
        types = [json.loads(x)["type"] for x in lines]
        self.assertEqual(types.count("copy_hl_espejo_open"), 1)

    def test_webhook_without_token_does_not_crash(self):
        st = L.empty_state()
        self.assertTrue(L.emit(st, {"type": "copy_hl_engine_gap", "event_id": "gap|1", "gap_sec": 40}))
        self.assertFalse(L.emit(st, {"type": "copy_hl_engine_gap", "event_id": "gap|1", "gap_sec": 40}))

    def test_levels(self):
        lv = L.levels(100, 1, 2)
        self.assertAlmostEqual(lv["sl"], 97)
        self.assertAlmostEqual(lv["tp1"], 106)
        self.assertAlmostEqual(lv["tp2"], 109)
        self.assertAlmostEqual(lv["notional"], 2.5 * 100 / 3)


if __name__ == "__main__":
    unittest.main()
