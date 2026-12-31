"""Portfolio limits, frozen rules and silence for the four upper-BB short paper books."""
import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bb_delta as bd
import bb_portfolio as bp
import bb_upper_short as bu
import paper

ROOT = Path(__file__).resolve().parent
DAY = 86_400_000
T0 = 1_735_689_600_000  # 2025-01-01 00:00 UTC


def _pos(coin, entry=100.0, stop=104.0):
    return {"coin": coin, "side": "short", "entry": entry, "stop": stop, "size": 25.0 / (stop - entry),
            "risk_usd": 25.0, "entry_t": T0}


class FrozenRulesTests(unittest.TestCase):
    def test_frozen_copy_hash(self):
        # v2 is active before trade #1
        data_v2 = (ROOT / "docs" / "FROZEN_RULES_v2.md").read_bytes()
        self.assertEqual(hashlib.sha256(data_v2).hexdigest(), bp.FROZEN_SHA256)
        self.assertIn(bp.FROZEN_SHA256, (ROOT / "docs" / "FROZEN_RULES_v2.sha256").read_text())
        self.assertEqual(bp.FROZEN_RULES_VERSION, "v2")
        self.assertEqual(bp.FROZEN_RULES_FILE, "docs/FROZEN_RULES_v2.md")
        # v1 remains untouched for audit history
        data_v1 = (ROOT / "docs" / "FROZEN_RULES.md").read_bytes()
        v1_sha = hashlib.sha256(data_v1).hexdigest()
        self.assertIn(v1_sha, (ROOT / "docs" / "FROZEN_RULES.sha256").read_text())

    def test_book_parameters(self):
        self.assertEqual(bu.MAX_POSITIONS, 10)
        for name in bd.BOOKS:
            self.assertEqual(bd.BOOKS[name]["max_positions"], 10, name)
        a = bd.BOOKS["bb_delta_adx_memes"]
        self.assertEqual(a["config_id"], "memes|short|adx_lt25|fixed_rr2|sl3.0")
        self.assertEqual(tuple(a["universe"]), ("DOGE", "kPEPE", "kBONK", "WIF", "kSHIB", "kFLOKI",
                                                "POPCAT", "BOME", "FARTCOIN", "MEME"))
        self.assertEqual((a["sl_atr"], a["rr"], a["adx_max"]), (3.0, 2.0, 25.0))
        self.assertEqual((bd.BOOKS["bb_delta_majors"]["sl_atr"], bd.BOOKS["bb_delta_majors"]["rr"]), (2.0, 3.0))
        self.assertEqual(bd.MAX_HOLD_15M, 768)
        self.assertEqual(bu.MAX_HOLD_BARS, 192)
        self.assertEqual(bp.RISK_USD, 25.0)
        self.assertEqual(paper.RISK_USD, 25.0)

    def test_segment_costs(self):
        self.assertEqual(bp.fee_rate("BTC"), 0.0010)
        self.assertEqual(bp.fee_rate("WIF"), 0.0016)
        row = {"status": "closed", "coin": "DOGE", "size_coins": "10", "entry": "1", "exit": "0.9",
               "gross_pnl": "1", "fees": "0.0133", "funding_pnl": "0.1", "risk_usd": "25"}
        bp.fee_adjust_row(row)
        self.assertAlmostEqual(float(row["fees"]), 0.0016 * 10 * 1.9)
        self.assertAlmostEqual(float(row["net_pnl"]), 1 - 0.0304 + 0.1)


class LimitTests(unittest.TestCase):
    def test_max_positions(self):
        led = bp.Ledger()
        positions = [_pos(f"C{i}") for i in range(9)]
        self.assertIsNone(led.entry_block(positions, 100.0))
        positions.append(_pos("C9"))
        self.assertEqual(led.entry_block(positions, 100.0), "skipped_cap")

    def test_gross_notional_cap(self):
        led = bp.Ledger()
        big = dict(_pos("BTC"), size=600.0)  # 60,000 notional > 5 x 10,000
        self.assertEqual(led.entry_block([big], 1.0), "skipped_gross")

    def test_daily_stop_blocks_rest_of_utc_day_only(self):
        led = bp.Ledger()
        led.start_bar(T0)
        led.mark_bar(T0 + 3_600_000, [], {})
        self.assertFalse(led.blocked)
        # realized loss of 460 USDC -> equity 9,540 <= 10,000 * (1 - 4.5%)
        led.realized = -460.0
        led.mark_bar(T0 + 7_200_000, [], {})
        self.assertTrue(led.blocked)
        self.assertEqual(led.entry_block([], 10.0), "skipped_daily_stop")
        led.realized = 0.0  # recovery does not lift the block
        led.mark_bar(T0 + 10_800_000, [], {})
        self.assertTrue(led.blocked)
        led.start_bar(T0 + DAY)  # next UTC day
        self.assertFalse(led.blocked)
        self.assertEqual(led.daily_stop_days, ["2025-01-01"])

    def test_daily_stop_counts_unrealized(self):
        led = bp.Ledger()
        led.start_bar(T0)
        led.mark_bar(T0 + 900_000, [], {})
        pos = dict(_pos("ETH", 100.0, 110.0), size=50.0)
        led.mark_bar(T0 + 1_800_000, [pos], {"ETH": 110.0})  # -500 unrealized plus costs
        self.assertTrue(led.blocked)

    def test_step_skips_when_daily_blocked(self):
        led = bp.Ledger()
        fx = json.load(gzip.open(ROOT / "tests" / "fixtures" / "bb_delta_slice.json.gz", "rt"))
        led.check_day = lambda *a, **k: None  # keep the block across days
        led.blocked = True
        led.day = bp.day_of(fx["start_ms"])
        rows = fx["coins"]["BTC"]
        hl = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in rows]
        bn = [{"t": r[0], "v": r[5], "tb": r[6]} for r in rows]
        prep = bd.prepare(hl, bn, fx["grid_start_ms"], fx["end_ms"])
        res = bd.step({"BTC": prep}, paper.empty_book("bb_delta_majors"), bd.BOOKS["bb_delta_majors"],
                      process_from=fx["start_ms"], latest_closed=fx["end_ms"], universe=("BTC",), ledger=led)
        self.assertEqual(res["positions"], [])
        self.assertEqual([r for r in res["rows"] if r["status"] == "closed"], [])
        self.assertGreater(sum(1 for r in res["rows"] if r["status"] == "skipped_daily_stop"), 0)


class ReviewTests(unittest.TestCase):
    def _rows(self, pnls):
        return [{"status": "closed", "net_pnl": str(v), "exit_time": "2026-12-31T00:00:00Z"} for v in pnls]

    def test_review_flags_logged_not_acted(self):
        led = bp.Ledger({}, self._rows([-10.0] * 25 + [5.0] * 15))
        rv = led.review()
        self.assertEqual(rv["closed_trades"], 40)
        self.assertIn("pause_review_pf_below_1_at_40", rv["flags"])
        self.assertEqual(rv["automatic_action"], "none (log only)")
        self.assertFalse(led.blocked)

    def test_review_before_40_no_flag(self):
        led = bp.Ledger({}, self._rows([-10.0] * 10))
        self.assertEqual(led.review()["flags"], [])

    def test_consider_live(self):
        led = bp.Ledger({}, self._rows([20.0] * 50 + [-10.0] * 30))
        rv = led.review()
        self.assertTrue(rv["consider_live"])
        st = led.state()
        self.assertEqual(st["frozen_rules_sha256"], bp.FROZEN_SHA256)
        self.assertIn("review_criteria", st)


class AdxMemesParityTests(unittest.TestCase):
    def test_parity_with_study_slice(self):
        fx = json.load(gzip.open(ROOT / "tests" / "fixtures" / "bb_delta_adx_slice.json.gz", "rt"))
        cfg = bd.BOOKS["bb_delta_adx_memes"]
        total = 0
        for coin, rows in fx["coins"].items():
            hl = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in rows]
            bn = [{"t": r[0], "v": r[5], "tb": r[6]} for r in rows]
            prep = bd.prepare(hl, bn, fx["grid_start_ms"], fx["end_ms"], with_adx=True)
            res = bd.step({coin: prep}, paper.empty_book("bb_delta_adx_memes"), cfg,
                          process_from=fx["start_ms"], latest_closed=fx["end_ms"], universe=(coin,))
            got = {paper.parse_iso(r["entry_time"]): r for r in res["rows"] if r["status"] == "closed"}
            opens = {p["entry_t"] for p in res["positions"]}
            exp = fx["trades"][coin]
            for e in exp:
                self.assertTrue(e["entry_t"] in got or e["entry_t"] in opens, (coin, paper.iso(e["entry_t"])))
                if e["entry_t"] in got:
                    g = got[e["entry_t"]]
                    self.assertLessEqual(abs(float(g["entry"]) - e["entry"]), 1e-6 * e["entry"])
                    if e["reason"] in ("stop", "tp", "time"):
                        self.assertEqual(g["exit_reason"], e["reason"], (coin, paper.iso(e["entry_t"])))
                total += 1
            extra = [t for t in list(got) + list(opens) if t not in {e["entry_t"] for e in exp}]
            self.assertEqual(extra, [], coin)
            self.assertEqual(res["events"], [])
        self.assertGreaterEqual(total, 25)

    def test_adx_filter_removes_trades(self):
        fx = json.load(gzip.open(ROOT / "tests" / "fixtures" / "bb_delta_adx_slice.json.gz", "rt"))
        rows = fx["coins"]["DOGE"]
        hl = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in rows]
        bn = [{"t": r[0], "v": r[5], "tb": r[6]} for r in rows]
        cfg = dict(bd.BOOKS["bb_delta_adx_memes"])
        plain = dict(cfg); plain.pop("adx_max")
        n_plain = len([r for r in bd.step({"DOGE": bd.prepare(hl, bn, fx["grid_start_ms"], fx["end_ms"])},
                                          paper.empty_book("x"), plain, process_from=fx["start_ms"],
                                          latest_closed=fx["end_ms"], universe=("DOGE",))["rows"]
                       if r["status"] == "closed"])
        self.assertGreater(n_plain, len(fx["trades"]["DOGE"]))


class SilenceAndWiringTests(unittest.TestCase):
    def test_all_books_listed(self):
        for name in bp.BOOKS:
            self.assertIn(name, paper.BOOKS)

    def test_state_scripts_persist_all_books(self):
        for name in ("scripts/save_state.sh", "scripts/restore_state.sh"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for book in bp.BOOKS:
                self.assertIn(f"data/{book}/open.json", text, name)
                self.assertIn(f"data/{book}/trades.csv", text, name)

    def test_paper_run_never_posts_bb_events(self):
        src = (ROOT / "paper_run.py").read_text(encoding="utf-8")
        block = src[src.index("# bb_upper_short: SILENT"):src.index("if events:")]
        self.assertNotIn("events.extend", block)
        self.assertNotIn("post_webhook", block)
        self.assertIn("bb_delta.BOOKS", block)

    def test_run_writes_portfolio_state_silently(self):
        fx = json.load(gzip.open(ROOT / "tests" / "fixtures" / "bb_delta_slice.json.gz", "rt"))
        rows = fx["coins"]["BTC"]
        hl = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in rows]
        bn = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5], "tb": r[6]} for r in rows]
        now_ms = hl[-1]["t"] + bd.M15 + 60_000
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(paper, "ROOT", Path(tmp)):
                for name in bd.BOOKS:
                    ev, changed, line = bd.run(name, {coin: hl for coin in ("BTC",)}, {}, {"BTC": bn},
                                              set(bd.POOL), set(), now_ms, fetch_funding=lambda *a: [])
                    self.assertEqual(ev, [])
                    book = paper.load_book(name)
                    self.assertTrue(book["silent"])
                    self.assertEqual(book["portfolio"]["max_positions"], 10)
                    self.assertEqual(book["portfolio"]["frozen_rules_sha256"], bp.FROZEN_SHA256)
                    self.assertIn("review", book["portfolio"])

    def test_modules_have_no_order_calls(self):
        for mod in ("bb_delta.py", "bb_upper_short.py", "bb_portfolio.py"):
            src = (ROOT / mod).read_text(encoding="utf-8").lower()
            for bad in ("post_webhook", "wundertrading", "detector.send", "/exchange"):
                self.assertNotIn(bad, src, mod)


if __name__ == "__main__":
    unittest.main()
