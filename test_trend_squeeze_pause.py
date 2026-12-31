"""squeeze4h stays paused; trend4h reactivated 2026-12-30. No network."""
import csv
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import paper
import paper_run
import squeeze4h

STEP = paper.FOUR_H_MS


def _candle(t, o, h, l, c, v=10.0):
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def _series(coin, candle, atr=2.0):
    return {coin: paper.index_series([candle], [atr])}


def _long(coin, entry=100.0, stop=90.0, entry_t=0):
    return {
        "coin": coin, "side": "long", "entry": entry, "stop": stop,
        "initial_stop": stop, "atr": 2.0, "signal_t": entry_t, "entry_t": entry_t,
        "size": 1.0, "risk_usd": 25.0, "highest_high": entry,
    }


def _cfg(book="trend4h", **over):
    base = {
        "book": book,
        "interval": STEP,
        "max_hold": 180,
        "max_positions": 10,
        "k": 3.0,
        "t_mult": None,
        "risk_usd": 25.0,
    }
    base.update(over)
    return base


class PauseSimulateTests(unittest.TestCase):
    def test_paused_signal_does_not_open_or_alert_entry(self):
        candle = _candle(STEP, 100, 110, 99, 108)
        series = _series("AAA", candle)
        result = paper.simulate(
            series, lambda coin, i: {"side": "long", "atr": 2.0},
            paper.empty_book("trend4h"), _cfg(),
            process_from=STEP, latest_closed=STEP, forming_t=STEP * 2,
            forming_opens={"AAA": 105.0}, marks={"AAA": 105.0},
            universe=["AAA"], funding={}, allow_entries=False,
        )
        self.assertEqual(result["positions"], [])
        self.assertEqual(result["pending_entries"], [])
        self.assertEqual(result["events"], [])
        self.assertEqual(result["rows"], [])

    def test_unpaused_signal_still_opens(self):
        candle = _candle(STEP, 100, 110, 99, 108)
        series = _series("AAA", candle)
        result = paper.simulate(
            series, lambda coin, i: {"side": "long", "atr": 2.0},
            paper.empty_book("trend4h"), _cfg(),
            process_from=STEP, latest_closed=STEP, forming_t=STEP * 2,
            forming_opens={"AAA": 105.0}, marks={"AAA": 105.0},
            universe=["AAA"], funding={},
        )
        self.assertEqual(len(result["positions"]), 1)
        self.assertEqual(result["events"][0]["type"], "trend4h_entry")

    def test_paused_open_long_still_stops_out(self):
        candle = _candle(STEP, 100, 101, 80, 85)
        series = _series("VVV", candle)
        book = paper.empty_book("squeeze4h")
        book["positions"] = [_long("VVV")]
        result = paper.simulate(
            series, lambda coin, i: {"side": "long", "atr": 2.0},
            book, _cfg(book="squeeze4h", t_mult=5.0, max_hold=240),
            process_from=STEP, latest_closed=STEP, forming_t=STEP * 2,
            forming_opens={}, marks={"VVV": 85.0},
            universe=["VVV"], funding={"VVV": []}, allow_entries=False,
        )
        self.assertEqual(result["positions"], [])
        self.assertEqual(result["rows"][0]["exit_reason"], "stop")
        self.assertEqual(result["rows"][0]["coin"], "VVV")
        self.assertEqual(result["events"][0]["type"], "squeeze4h_exit")
        self.assertFalse(any(e["type"].endswith("_entry") for e in result["events"]))

    def test_paused_reverse_exits_without_reentry(self):
        candle = _candle(STEP, 100, 110, 99, 108)
        series = _series("AAA", candle)
        book = paper.empty_book("trend4h")
        book["positions"] = [_long("AAA", stop=50.0)]
        result = paper.simulate(
            series, lambda coin, i: {"side": "short", "atr": 2.0},
            book, _cfg(),
            process_from=STEP, latest_closed=STEP, forming_t=STEP * 2,
            forming_opens={"AAA": 105.0}, marks={"AAA": 105.0},
            universe=["AAA"], funding={"AAA": []}, allow_entries=False,
        )
        self.assertEqual(result["positions"], [])
        self.assertEqual(result["pending_entries"], [])
        self.assertEqual(result["rows"][0]["exit_reason"], "reverse")
        self.assertEqual([e["type"] for e in result["events"]], ["trend4h_exit"])

    def test_paused_pending_entry_is_dropped_pending_exit_still_fills(self):
        candle = _candle(STEP, 100, 101, 99, 100)
        series = {
            "AAA": paper.index_series([candle], [2.0]),
            "BBB": paper.index_series([dict(candle)], [2.0]),
        }
        book = paper.empty_book("trend4h")
        book["positions"] = [_long("AAA", stop=10.0)]
        book["pending_exits"] = [{"coin": "AAA", "fill_t": STEP, "reason": "reverse"}]
        book["pending_entries"] = [{
            "coin": "BBB", "side": "long", "atr": 2.0, "signal_t": 0,
            "fill_t": STEP, "reverse": False,
        }]
        result = paper.simulate(
            series, lambda coin, i: None, book, _cfg(),
            process_from=STEP, latest_closed=STEP, forming_t=STEP * 2,
            forming_opens={}, marks={"AAA": 100.0, "BBB": 100.0},
            universe=["AAA", "BBB"], funding={"AAA": []}, allow_entries=False,
        )
        self.assertEqual(result["positions"], [])
        self.assertEqual(result["pending_entries"], [])
        self.assertEqual(result["rows"][0]["exit_reason"], "reverse")
        self.assertEqual(result["events"][0]["type"], "trend4h_exit")

    def test_paused_time_exit_still_closes(self):
        candle = _candle(2 * STEP, 100, 101, 99, 100)
        series = _series("ZEC", candle, atr=1.0)
        book = paper.empty_book("squeeze4h")
        book["positions"] = [_long("ZEC", stop=10.0, entry_t=0)]
        result = paper.simulate(
            series, lambda coin, i: None, book,
            _cfg(book="squeeze4h", t_mult=5.0, max_hold=2),
            process_from=2 * STEP, latest_closed=2 * STEP, forming_t=3 * STEP,
            forming_opens={}, marks={"ZEC": 100.0},
            universe=["ZEC"], funding={"ZEC": []}, allow_entries=False,
        )
        self.assertEqual(result["positions"], [])
        self.assertEqual(result["rows"][0]["exit_reason"], "time")
        self.assertEqual(result["events"][0]["type"], "squeeze4h_exit")


class PauseRunBookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(paper, "ROOT", self.root))
        self.stack.enter_context(mock.patch.object(paper, "log"))
        self.stack.enter_context(mock.patch.object(
            paper, "fetch_funding", return_value=[]))
        self.now = datetime(2026, 12, 29, 5, 2, tzinfo=timezone.utc)
        self.now_ms = int(self.now.timestamp() * 1000)
        self.latest = paper.latest_closed_open(self.now_ms, STEP)
        self.forming_t = self.now_ms - (self.now_ms % STEP)

    def _save_history(self, name, trades):
        paper.save_book(name, paper.empty_book(name))
        path = self.root / "data" / name / "trades.csv"
        with path.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=["status", "coin", "exit_time", "r"])
            writer.writeheader()
            for row in trades:
                writer.writerow(row)
        return path.read_bytes()

    def test_paused_books_are_listed(self):
        self.assertEqual(paper_run.PAUSED_BOOKS, {
            "c1_maker": "2026-12-29",
            "squeeze4h": "2026-12-29",
        })
        self.assertNotIn("trend4h", paper_run.PAUSED_BOOKS)
        self.assertEqual(paper_run.RETIRED_BOOKS, {"trapped_shorts1h"})

    def test_paused_run_book_blocks_new_squeeze_entries(self):
        before = self._save_history("squeeze4h", [
            {"status": "closed", "coin": "UNI", "exit_time": "2026-12-20T00:00:00Z", "r": "1.0"},
        ])
        book = paper.load_book("squeeze4h")
        book["last_processed_open_ms"] = self.latest - STEP
        paper.save_book("squeeze4h", book)
        candle = _candle(self.latest, 100, 110, 99, 108)
        events, mutated, line = paper_run.run_book(
            "squeeze4h", squeeze4h.CFG, _series("VVV", candle),
            lambda coin, i: {"side": "long", "atr": 2.0},
            ["VVV"], {"VVV": 105.0}, self.now_ms, {"VVV": 105.0},
        )
        self.assertTrue(mutated)
        self.assertEqual(events, [])
        self.assertEqual(paper.load_book("squeeze4h")["positions"], [])
        self.assertIn("pausado desde 2026-12-29", line)
        after = (self.root / "data" / "squeeze4h" / "trades.csv").read_bytes()
        self.assertEqual(after, before)

    def test_paused_run_book_still_closes_an_open_squeeze_long(self):
        self._save_history("squeeze4h", [
            {"status": "closed", "coin": "UNI", "exit_time": "2026-12-20T00:00:00Z", "r": "-0.5"},
        ])
        book = paper.load_book("squeeze4h")
        book["last_processed_open_ms"] = self.latest - STEP
        book["positions"] = [_long("VVV", entry_t=self.latest - STEP)]
        paper.save_book("squeeze4h", book)
        candle = _candle(self.latest, 100, 101, 80, 85)
        events, mutated, _line = paper_run.run_book(
            "squeeze4h", squeeze4h.CFG, _series("VVV", candle),
            lambda coin, i: {"side": "long", "atr": 2.0},
            ["VVV"], {}, self.now_ms, {"VVV": 85.0},
        )
        self.assertTrue(mutated)
        self.assertEqual(paper.load_book("squeeze4h")["positions"], [])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "squeeze4h_exit")
        self.assertEqual(events[0]["coin"], "VVV")
        self.assertEqual(events[0]["exit_reason"], "stop")
        with (self.root / "data" / "squeeze4h" / "trades.csv").open() as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(rows[0]["coin"], "UNI")
        self.assertEqual(rows[-1]["coin"], "VVV")
        self.assertEqual(rows[-1]["status"], "closed")

    def test_reactivated_trend_run_book_still_closes_an_open_short(self):
        self._save_history("trend4h", [
            {"status": "closed", "coin": "ETH", "exit_time": "2026-12-20T00:00:00Z", "r": "0.2"},
        ])
        book = paper.load_book("trend4h")
        book["last_processed_open_ms"] = self.latest - STEP
        book["positions"] = [{
            "coin": "BTC", "side": "short", "entry": 100.0, "stop": 110.0,
            "initial_stop": 110.0, "atr": 2.0, "signal_t": self.latest - STEP,
            "entry_t": self.latest - STEP, "size": 1.0, "risk_usd": 25.0,
            "highest_high": None,
        }]
        paper.save_book("trend4h", book)
        candle = _candle(self.latest, 100, 120, 99, 115)
        events, mutated, line = paper_run.run_book(
            "trend4h", _cfg(), _series("BTC", candle),
            lambda coin, i: None,
            ["BTC"], {}, self.now_ms, {"BTC": 115.0},
        )
        self.assertTrue(mutated)
        self.assertEqual(paper.load_book("trend4h")["positions"], [])
        self.assertEqual(events[0]["type"], "trend4h_exit")
        self.assertEqual(events[0]["exit_reason"], "stop")
        self.assertNotIn("pausado", line)
        with (self.root / "data" / "trend4h" / "trades.csv").open() as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(rows[0]["coin"], "ETH")
        self.assertEqual(rows[-1]["coin"], "BTC")

    def test_reactivated_trend_run_book_opens_new_entries(self):
        before = self._save_history("trend4h", [
            {"status": "closed", "coin": "BTC", "exit_time": "2026-12-20T00:00:00Z", "r": "1.0"},
        ])
        book = paper.load_book("trend4h")
        book["last_processed_open_ms"] = self.latest - STEP
        paper.save_book("trend4h", book)
        candle = _candle(self.latest, 100, 110, 99, 108)
        events, mutated, line = paper_run.run_book(
            "trend4h", _cfg(), _series("AAA", candle),
            lambda coin, i: {"side": "long", "atr": 2.0},
            ["AAA"], {"AAA": 105.0}, self.now_ms, {"AAA": 105.0},
        )
        self.assertTrue(mutated)
        self.assertEqual(len(paper.load_book("trend4h")["positions"]), 1)
        self.assertEqual(events[0]["type"], "trend4h_entry")
        self.assertNotIn("pausado", line)
        after = (self.root / "data" / "trend4h" / "trades.csv").read_bytes()
        self.assertEqual(after, before)

    def test_reactivated_trend_reverse_exits_and_reenters(self):
        paper.save_book("trend4h", paper.empty_book("trend4h"))
        book = paper.load_book("trend4h")
        book["last_processed_open_ms"] = self.latest - STEP
        book["positions"] = [_long("AAA", stop=50.0, entry_t=self.latest - STEP)]
        paper.save_book("trend4h", book)
        candle = _candle(self.latest, 100, 110, 99, 108)
        events, mutated, _line = paper_run.run_book(
            "trend4h", _cfg(), _series("AAA", candle),
            lambda coin, i: {"side": "short", "atr": 2.0},
            ["AAA"], {"AAA": 105.0}, self.now_ms, {"AAA": 105.0},
        )
        self.assertTrue(mutated)
        kinds = [event["type"] for event in events]
        self.assertEqual(kinds, ["trend4h_exit", "trend4h_entry"])
        self.assertEqual(events[0]["exit_reason"], "reverse")
        positions = paper.load_book("trend4h")["positions"]
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["side"], "short")


class PauseWeeklyAndWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(paper, "ROOT", self.root))
        self.stack.enter_context(mock.patch.object(paper, "log"))
        self.now = datetime(2026, 12, 29, 8, 2, tzinfo=timezone.utc)
        self.now_ms = int(self.now.timestamp() * 1000)
        for name in paper.BOOKS:
            paper.save_book(name, paper.empty_book(name))
        for name, coin in (("trend4h", "BTC"), ("squeeze4h", "ZEC")):
            path = self.root / "data" / name / "trades.csv"
            with path.open("w", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=["status", "coin", "exit_time", "r"])
                writer.writeheader()
                writer.writerow({"status": "closed", "coin": coin,
                                 "exit_time": "2026-12-27T10:00:00Z", "r": "1.5"})
            book = paper.load_book(name)
            if name == "squeeze4h":
                book["positions"] = [_long("ZEC")]
            paper.save_book(name, book)
        self.trend_before = {
            p.name: p.read_bytes() for p in (self.root / "data" / "trend4h").iterdir()
        }
        self.squeeze_before = {
            p.name: p.read_bytes() for p in (self.root / "data" / "squeeze4h").iterdir()
        }

    def test_weekly_keeps_trend_history_and_marks_remaining_paused_books(self):
        payload = paper_run._weekly_payload(self.now_ms)
        books = payload["books"]
        self.assertNotIn("paused", books["trend4h"])
        self.assertNotIn("paused_since", books["trend4h"])
        for name in ("squeeze4h", "c1_maker"):
            self.assertTrue(books[name]["paused"])
            self.assertEqual(books[name]["paused_since"], "2026-12-29")
        self.assertEqual(books["trend4h"]["closed_trades"], 1)
        self.assertEqual(books["trend4h"]["cumulative_r"], 1.5)
        self.assertEqual(books["squeeze4h"]["closed_trades"], 1)
        self.assertEqual(books["squeeze4h"]["open_count"], 1)
        self.assertNotIn("paused", books["trapped_shorts1h"])
        self.assertEqual(
            {p.name: p.read_bytes() for p in (self.root / "data" / "trend4h").iterdir()},
            self.trend_before,
        )
        self.assertEqual(
            {p.name: p.read_bytes() for p in (self.root / "data" / "squeeze4h").iterdir()},
            self.squeeze_before,
        )

    def test_weekly_run_sends_paused_flags_except_trend4h(self):
        summary = self.root / "summary.md"
        self.stack.enter_context(mock.patch.dict(
            os.environ, {"GITHUB_STEP_SUMMARY": str(summary), "TREND4H_TEST": "false"}))
        assets = [{"coin": "AAA", "dex": "main", "mark": 10}]
        self.stack.enter_context(mock.patch.object(
            paper_run.perps_all, "scan", return_value={"assets": assets}))
        self.stack.enter_context(mock.patch.object(
            paper_run.perps_all, "post", return_value=[{"universe": [{"name": "AAA"}]}, [{}]]))
        self.stack.enter_context(mock.patch.object(paper, "append_market_log", return_value=False))
        self.stack.enter_context(mock.patch.object(paper, "liquid_coins", return_value=["AAA"]))
        self.stack.enter_context(mock.patch.object(paper_run, "_fetch_closed", return_value=({}, {})))
        self.stack.enter_context(mock.patch.object(
            paper_run, "run_trend", return_value=([], False, "trend4h ok")))
        self.stack.enter_context(mock.patch.object(
            paper_run, "run_squeeze", return_value=([], False, "squeeze4h ok")))
        self.stack.enter_context(mock.patch.object(
            paper_run, "_collect_research", return_value=(False, [])))
        webhook = self.stack.enter_context(mock.patch.object(
            paper, "post_webhook", return_value="posted"))
        self.stack.enter_context(mock.patch.object(paper, "spans_warmup", return_value=True))
        self.stack.enter_context(mock.patch.object(
            paper, "fetch_candles", side_effect=AssertionError("unexpected network access")))
        self.stack.enter_context(mock.patch.object(
            paper_run.bb_delta, "check_connectivity", return_value={}))
        self.assertTrue(paper_run.run(self.now))
        weekly = [item for call in webhook.call_args_list
                  for item in call.args[0] if item.get("type") == "trend4h_weekly"]
        self.assertEqual(len(weekly), 1)
        self.assertNotIn("paused", weekly[0]["books"]["trend4h"])
        self.assertNotIn("paused_since", weekly[0]["books"]["trend4h"])
        self.assertEqual(weekly[0]["books"]["trend4h"]["closed_trades"], 1)
        self.assertEqual(weekly[0]["books"]["trend4h"]["cumulative_r"], 1.5)
        for name in ("squeeze4h", "c1_maker"):
            self.assertTrue(weekly[0]["books"][name]["paused"])
        sent = [item for call in webhook.call_args_list for item in call.args[0]]
        self.assertFalse(any(str(item.get("type", "")).endswith("_entry") for item in sent))

    def test_state_scripts_keep_4h_history_and_workflow_stays_active(self):
        root = Path(__file__).resolve().parent
        restore = (root / "scripts" / "restore_state.sh").read_text(encoding="utf-8")
        save = (root / "scripts" / "save_state.sh").read_text(encoding="utf-8")
        workflow = (root / ".github" / "workflows" / "trend4h.yml").read_text(encoding="utf-8")
        script = (root / "scripts" / "paper_run.sh").read_text(encoding="utf-8")
        for name in ("trend4h", "squeeze4h"):
            self.assertIn(f"data/{name}/open.json", restore)
            self.assertIn(f"data/{name}/trades.csv", restore)
            self.assertIn(name, save)
        self.assertIn("cron:", workflow)
        self.assertNotIn("if: false", workflow)
        self.assertIn("trend4h reactivated 2026-12-30, paper only", workflow)
        self.assertIn("trend4h reactivated 2026-12-30, paper only", script)
        detector = (root / ".github" / "workflows" / "explosion-detector.yml").read_text(
            encoding="utf-8")
        self.assertIn("Detector de explosiones", detector)


if __name__ == "__main__":
    unittest.main()
