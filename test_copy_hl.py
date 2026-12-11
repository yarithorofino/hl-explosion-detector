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

    def test_cold_start_with_open_positions_emits_no_fills(self):
        held_seen = L.CFG["espejo_wallets"][0]
        held_new = L.CFG["espejo_wallets"][1]
        L.ST["seen_wallet"] = {held_seen: 1}
        L.ST["snap"] = {held_seen: {}}
        L.ST["espejo"] = {}
        L.ST["filtrado"] = {}
        L.ST["cons"] = {}
        L.MIDS["DOGE"] = 1.0
        L.MIDS["WIF"] = 2.0

        def fake_positions(addr):
            if addr == held_seen:
                return {"DOGE": -5.0, "WIF": 3.0}
            if addr == held_new:
                return {"DOGE": -2.0}
            return {}

        with mock.patch.object(L, "positions", side_effect=fake_positions):
            L.startup_baseline()
        lines = Path(L.OUTBOX).read_text(encoding="utf-8").splitlines() if Path(L.OUTBOX).exists() else []
        types = [json.loads(ln)["payload"]["type"] for ln in lines if ln.strip()]
        self.assertEqual([t for t in types if t.endswith("_fill")], [])
        self.assertEqual(L.ST["espejo"], {})
        self.assertEqual(L.ST["filtrado"], {})
        self.assertEqual(L.ST["snap"][held_seen]["DOGE"], -5.0)
        self.assertEqual(L.ST["snap"][held_new]["DOGE"], -2.0)
        self.assertIn(held_new, L.ST["seen_wallet"])
        self.assertGreaterEqual(len(L.ST["cons"]["DOGE|-1"]), 2)

    def test_gap_fill_after_heartbeat_is_a_trade(self):
        w = L.CFG["espejo_wallets"][0]
        hb = L.now_ms() - 5 * 60 * 1000
        Path(L.HEART).write_text(json.dumps({"now": hb}), encoding="utf-8")
        L.ST["seen_wallet"] = {w: 1}
        L.ST["snap"] = {w: {}}
        L.ST["espejo"] = {}
        L.ST["fill_hashes"] = []
        L.ST["fills_cursor"] = {}
        L.MIDS["DOGE"] = 1.0

        def fake_positions(addr):
            return {"DOGE": 4.0} if addr == w else {}

        def fake_hl(body, weight=2, tries=5):
            self.assertEqual(body.get("type"), "userFillsByTime")
            return [{"hash": "abc", "tid": 7, "coin": "DOGE", "time": hb + 1000}]

        with mock.patch.object(L, "positions", side_effect=fake_positions), mock.patch.object(L, "hl", side_effect=fake_hl):
            L.startup_baseline()
        self.assertIn(f"{w}|DOGE", L.ST["espejo"])
        self.assertEqual(L.ST["espejo"][f"{w}|DOGE"]["side"], 1)

    def test_fill_before_heartbeat_stays_baseline(self):
        w = L.CFG["espejo_wallets"][0]
        hb = L.now_ms() - 5 * 60 * 1000
        Path(L.HEART).write_text(json.dumps({"now": hb}), encoding="utf-8")
        L.ST["seen_wallet"] = {w: 1}
        L.ST["snap"] = {w: {}}
        L.ST["espejo"] = {}
        L.MIDS["DOGE"] = 1.0

        def fake_positions(addr):
            return {"DOGE": 4.0} if addr == w else {}

        def fake_hl(body, weight=2, tries=5):
            return [{"hash": "old", "tid": 1, "coin": "DOGE", "time": hb - 1000}]

        with mock.patch.object(L, "positions", side_effect=fake_positions), mock.patch.object(L, "hl", side_effect=fake_hl):
            L.startup_baseline()
        self.assertEqual(L.ST["espejo"], {})
        self.assertEqual(L.ST["snap"][w]["DOGE"], 4.0)

    def test_void_startup_bug_sends_no_exit(self):
        w = "0xb5ce8de93be2e138fb56ad4ecd88129a0cfb1a14"
        sig = 1796971033165
        L.ST["event_ids"] = [f"copy_hl_espejo_fill:{w}:CASHCAT:{sig}", "copy_hl_filtrado_fill:CASHCAT:{sig}"]
        L.ST["espejo"] = {f"{w}|CASHCAT": {"wallet": w, "coin": "CASHCAT", "side": -1, "signal_t": sig, "entry": 1, "entry_t": sig}}
        L.ST["filtrado"] = {"CASHCAT": {"coin": "CASHCAT", "side": -1, "signal_t": sig, "entry": 1}}
        L.ST["closed"] = [{"book": "espejo", "coin": "CASHCAT", "signal_t": sig, "net": 12.5}]
        rec = {"received_at": "t", "source": "copy_hl_live", "payload": {
            "type": "copy_hl_espejo_fill", "event_id": f"copy_hl_espejo_fill:{w}:CASHCAT:{sig}",
            "coin": "CASHCAT", "pnl_usd": 3}}
        Path(L.OUTBOX).write_text(json.dumps(rec) + "\n", encoding="utf-8")
        ev = L.void_inherited_startup_bug()
        self.assertEqual(ev["type"], "copy_hl_void")
        self.assertEqual(ev["reason"], "inherited at startup (bug)")
        self.assertEqual(L.ST["espejo"], {})
        self.assertNotIn("CASHCAT", L.ST["filtrado"])
        self.assertEqual(L.ST["closed"], [])
        rows = [json.loads(ln) for ln in Path(L.OUTBOX).read_text(encoding="utf-8").splitlines()]
        kinds = [r["payload"]["type"] for r in rows]
        self.assertNotIn("copy_hl_espejo_exit", kinds)
        self.assertNotIn("copy_hl_filtrado_exit", kinds)
        self.assertEqual(kinds.count("copy_hl_void"), 1)
        marked = [r for r in rows if r["payload"].get("event_id", "").startswith("copy_hl_espejo_fill")]
        self.assertTrue(marked[0]["voided"])
        self.assertEqual(marked[0]["void_reason"], "inherited at startup (bug)")
        self.assertIsNone(marked[0]["payload"]["pnl_usd"])
        self.assertIsNone(L.void_inherited_startup_bug())

    def test_webhook_without_token_is_outbox_only(self):
        self.assertFalse(L._webhook_on())
        self.assertEqual(L.post({"type": "copy_hl_engine_gap", "event_id": "x"}), "outbox_only")


if __name__ == "__main__":
    unittest.main()
