"""Tests for the silent paper book bb_upper_short."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bb_upper_short as bb
import paper
import paper_run

ROOT = Path(__file__).resolve().parent
FIX = ROOT / "tests" / "fixtures" / "bb_upper_short_slice.json.gz"
H = bb.HOUR_MS


def _load():
    with gzip.open(FIX, "rt") as fh:
        return json.load(fh)


def _candles(rows):
    return [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": 1.0} for r in rows]


class ParityTests(unittest.TestCase):
    def test_config_and_universe(self):
        self.assertEqual(bb.CONFIG_ID, "BM|pooled_crypto|1h_2bar|bb2.5|touch|turn|rsi14|rr2|sl3.0|short")
        self.assertEqual(len(bb.UNIVERSE), 30)
        self.assertEqual(bb.MAX_HOLD_BARS, 192)
        self.assertEqual((bb.BB_PERIOD, bb.BB_MULT, bb.SL_ATR, bb.TP_R), (20, 2.5, 3.0, 2.0))

    def test_signal_parity_with_study_slice(self):
        fx = _load()
        total = 0
        for coin in fx["coins"]:
            series = {coin: bb.prepare(_candles(fx["coins"][coin]))}
            book = paper.empty_book(bb.BOOK)
            res = bb.step(series, book, process_from=fx["start_ms"], latest_closed=fx["end_ms"],
                          universe=(coin,))
            got = sorted(
                (paper.parse_iso(r["entry_time"]), float(r["entry"]), float(r["exit"]), r["exit_reason"])
                for r in res["rows"] if r["status"] == "closed"
            )
            exp = fx["trades"][coin]
            self.assertEqual(len(got), len(exp), coin)
            for g, e in zip(got, exp):
                self.assertEqual(g[0], e["entry_t"], coin)
                self.assertLessEqual(abs(g[1] - e["entry"]), 1e-6 * abs(e["entry"]), coin)
                self.assertLessEqual(abs(g[2] - e["exit"]), 1e-6 * abs(e["exit"]), coin)
                self.assertEqual(g[3], e["reason"], coin)
                total += 1
        self.assertGreaterEqual(total, 40)

    def test_hourly_live_path_matches_batch(self):
        """Hour-by-hour stepping with the forming open gives the same trades as one batch."""
        fx = _load()
        coin = "NEAR"
        cs = _candles(fx["coins"][coin])
        by_t = {c["t"]: c for c in cs}
        start = fx["start_ms"]
        batch = bb.step({coin: bb.prepare(cs)}, paper.empty_book(bb.BOOK), process_from=start,
                        latest_closed=fx["end_ms"], universe=(coin,))
        book = paper.empty_book(bb.BOOK)
        rows = []
        T = start + H  # run time: closed up to T-1h, forming bar T
        while T <= fx["end_ms"] + H:
            closed = [c for c in cs if c["t"] + H <= T]
            latest = T - H
            last = book.get("last_processed_open_ms")
            pf = latest if last is None else int(last) + H
            if last is None:
                pf = start  # start the live book at the slice start
            fo = {coin: by_t[T]["o"]} if T in by_t else {}
            res = bb.step({coin: bb.prepare(closed)}, book, process_from=pf, latest_closed=latest,
                          forming_t=T, forming_opens=fo, universe=(coin,))
            book["positions"] = res["positions"]
            book["pending_entries"] = res["pending_entries"]
            book["last_processed_open_ms"] = latest
            rows += [r for r in res["rows"] if r["status"] == "closed"]
            T += H
        key = lambda r: (r["entry_time"], r["exit_time"], r["entry"], r["exit"], r["exit_reason"])
        self.assertEqual(sorted(map(key, rows)), sorted(map(key, [r for r in batch["rows"] if r["status"] == "closed"])))
        self.assertGreater(len(rows), 5)


def _flat_series(coin, bars):
    return {coin: bb.prepare(bars)}


class SizingAndExitTests(unittest.TestCase):
    def test_sizing_quarter_percent_of_10000(self):
        self.assertEqual(bb.RISK_USD, 25.0)
        self.assertEqual(paper.EQUITY_USDC, 10_000.0)
        pos = bb._open("BTC", 100.0, 0, {"atr": 2.0, "signal_t": 0})
        self.assertAlmostEqual(pos["stop"], 106.0)
        self.assertAlmostEqual(pos["tp"], 88.0)
        self.assertAlmostEqual(pos["size"] * (pos["stop"] - pos["entry"]), 25.0)

    def _run_with_position(self, bars_after, pos_extra=None):
        coin = "BTC"
        t0 = 1_700_000_000_000 - (1_700_000_000_000 % H)
        bars = [{"t": t0 + i * H, "o": 100.0, "h": 100.5, "l": 99.5, "c": 100.0, "v": 1.0} for i in range(3)]
        for i, (o, h, l, c) in enumerate(bars_after):
            bars.append({"t": t0 + (3 + i) * H, "o": o, "h": h, "l": l, "c": c, "v": 1.0})
        pos = bb._open(coin, 100.0, t0 + 2 * H, {"atr": 2.0, "signal_t": t0 + H})
        pos["last_checked_t"] = t0 + 2 * H
        pos["hold_bars"] = 1
        if pos_extra:
            pos.update(pos_extra)
        book = paper.empty_book(bb.BOOK)
        book["positions"] = [pos]
        res = bb.step(_flat_series(coin, bars), book, process_from=t0 + 3 * H,
                      latest_closed=bars[-1]["t"], universe=(coin,))
        return res, t0

    def test_stop_exit(self):
        res, t0 = self._run_with_position([(100.0, 106.5, 99.0, 105.0)])
        closed = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["exit_reason"], "stop")
        self.assertAlmostEqual(float(closed[0]["exit"]), 106.0)
        self.assertEqual(res["positions"], [])

    def test_stop_gap_fills_at_open(self):
        res, _ = self._run_with_position([(107.0, 108.0, 106.5, 107.5)])
        closed = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(closed[0]["exit_reason"], "stop")
        self.assertAlmostEqual(float(closed[0]["exit"]), 107.0)

    def test_tp_exit(self):
        res, _ = self._run_with_position([(99.0, 99.5, 87.5, 88.0)])
        closed = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(closed[0]["exit_reason"], "tp")
        self.assertAlmostEqual(float(closed[0]["exit"]), 88.0)
        self.assertGreater(float(closed[0]["r"]), 1.5)

    def test_stop_wins_tie(self):
        res, _ = self._run_with_position([(100.0, 106.5, 87.0, 90.0)])
        closed = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(closed[0]["exit_reason"], "stop")

    def test_time_exit_after_192_bars(self):
        res, _ = self._run_with_position([(101.0, 101.5, 100.5, 101.0)], {"hold_bars": 192})
        closed = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(closed[0]["exit_reason"], "time")
        self.assertAlmostEqual(float(closed[0]["exit"]), 101.0)

    def test_step_never_returns_events(self):
        res, _ = self._run_with_position([(99.0, 99.5, 87.5, 88.0)])
        self.assertEqual(res["events"], [])


class SilenceTests(unittest.TestCase):
    def test_book_in_weekly_books_only(self):
        self.assertIn("bb_upper_short", paper.BOOKS)
        self.assertTrue(bb.SILENT)

    def test_run_returns_no_events_and_writes_state(self):
        fx = _load()
        coin = "BTC"
        cs = _candles(fx["coins"][coin])
        now_ms = cs[-1]["t"] + H + 60_000
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(paper, "ROOT", Path(tmp)):
                ev, changed, line = bb.run({coin: cs}, {}, set(bb.UNIVERSE), set(), now_ms,
                                          fetch_funding=lambda *a: [])
                self.assertEqual(ev, [])
                self.assertTrue((Path(tmp) / "data" / bb.BOOK / "open.json").exists())
                book = paper.load_book(bb.BOOK)
                self.assertTrue(book["silent"])
                self.assertEqual(book["last_processed_open_ms"], cs[-1]["t"])

    def test_paper_run_does_not_post_book_events(self):
        src = (ROOT / "paper_run.py").read_text(encoding="utf-8")
        self.assertIn("bb_upper_short.run(", src)
        self.assertNotIn("events.extend(ev)\n            # Silent", src)
        block = src[src.index("# bb_upper_short: SILENT"):src.index("if events:")]
        self.assertNotIn("events.extend", block)
        self.assertNotIn("post_webhook", block)
        upper = src[src.index("# bb_upper_short: SILENT"):src.index("# bb_delta_majors / bb_delta_pool: SILENT")]
        self.assertNotIn("binance_1h=bb_bn", upper)
        self.assertNotIn("fetch_binance_15m", upper)

    def test_no_webhook_or_wundertrading_in_module(self):
        src = (ROOT / "bb_upper_short.py").read_text(encoding="utf-8").lower()
        for bad in ("post_webhook", "wundertrading", "detector.send", "urlopen", "requests."):
            self.assertNotIn(bad, src)

    def test_state_scripts_persist_book(self):
        for name in ("scripts/save_state.sh", "scripts/restore_state.sh"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("data/bb_upper_short/open.json", text, name)
            self.assertIn("data/bb_upper_short/trades.csv", text, name)

    def test_paused_books_unchanged(self):
        self.assertEqual(set(paper_run.PAUSED_BOOKS), {"c1_maker", "squeeze4h"})


if __name__ == "__main__":
    unittest.main()
