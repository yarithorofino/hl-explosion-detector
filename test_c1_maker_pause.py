"""c1_maker pause: other books continue and history is preserved. No network."""
import csv
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import c1_maker
import paper
import paper_run


class C1MakerPauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(paper, "ROOT", self.root))
        self.stack.enter_context(mock.patch.object(paper, "log"))
        for module, attr in ((paper, "fetch_candles"), (paper, "fetch_funding"),
                             (paper_run.perps_all, "post"), (c1_maker, "fetch_l2")):
            self.stack.enter_context(mock.patch.object(
                module, attr, side_effect=AssertionError("unexpected network access")))
        self.stack.enter_context(mock.patch.object(
            paper_run.bb_delta, "check_connectivity", return_value={}))
        self.now = datetime(2026, 12, 29, 1, 2, tzinfo=timezone.utc)
        self.now_ms = int(self.now.timestamp() * 1000)
        for name in paper.BOOKS:
            paper.save_book(name, paper.empty_book(name))
        self.c1 = self.root / "data" / "c1_maker"
        # Deliberately preserve original formatting, not just equivalent JSON.
        body = json.loads((self.c1 / "open.json").read_text())
        body["last_processed_open_ms"] = self.now_ms - 48 * paper.HOUR_MS
        (self.c1 / "open.json").write_text(json.dumps(body) + "\n")
        with (self.c1 / "trades.csv").open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=["status", "coin", "exit_time", "r"])
            writer.writeheader()
            writer.writerow({"status": "closed", "coin": "AAA",
                             "exit_time": "2026-12-27T10:00:00Z", "r": "1.0"})
            writer.writerow({"status": "closed", "coin": "BBB",
                             "exit_time": "2026-12-27T11:00:00Z", "r": "-1.0"})
            writer.writerow({"status": "unfilled", "coin": "CCC",
                             "exit_time": "", "r": "0.8"})
        self.before = self.snapshot()
        self.summary = self.root / "summary.md"
        self.stack.enter_context(mock.patch.dict(
            os.environ, {"GITHUB_STEP_SUMMARY": str(self.summary), "TREND4H_TEST": "false"}))
        assets = [{"coin": "AAA", "dex": "main", "mark": 10}]
        self.stack.enter_context(mock.patch.object(
            paper_run.perps_all, "scan", return_value={"assets": assets}))
        self.stack.enter_context(mock.patch.object(
            paper_run.perps_all, "post", return_value=[{"universe": [{"name": "AAA"}]}, [{}]]))
        self.stack.enter_context(mock.patch.object(paper, "append_market_log", return_value=False))
        self.stack.enter_context(mock.patch.object(paper, "liquid_coins", return_value=["AAA"]))
        self.stack.enter_context(mock.patch.object(paper_run, "_fetch_closed", return_value=({}, {})))
        self.trend = self.stack.enter_context(mock.patch.object(
            paper_run, "run_trend",
            return_value=([{"type": "trend4h_entry", "book": "trend4h"}], True, "trend4h ok")))
        self.squeeze = self.stack.enter_context(mock.patch.object(
            paper_run, "run_squeeze", return_value=([], True, "squeeze4h ok")))
        self.research = self.stack.enter_context(mock.patch.object(
            paper_run, "_collect_research", return_value=(True, ["- research ok"])))
        self.webhook = self.stack.enter_context(mock.patch.object(
            paper, "post_webhook", return_value="posted"))
        self.stack.enter_context(mock.patch.object(
            paper, "spans_warmup", return_value=True))

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.c1.iterdir()}

    def test_paused_run_skips_only_c1_and_preserves_history(self):
        self.assertEqual(paper_run.PAUSED_BOOKS["c1_maker"], "2026-12-29")
        self.assertEqual(paper_run.PAUSED_BOOKS["squeeze4h"], "2026-12-29")
        self.assertNotIn("trend4h", paper_run.PAUSED_BOOKS)
        self.assertEqual(paper_run.RETIRED_BOOKS, {"trapped_shorts1h"})
        with mock.patch.object(c1_maker, "run", side_effect=AssertionError("c1_maker ran")) as engine:
            self.assertEqual(paper_run.main(), 0)
        engine.assert_not_called()
        self.trend.assert_called_once()
        self.squeeze.assert_called_once()
        self.research.assert_called_once()
        self.assertEqual(self.snapshot(), self.before)
        self.assertTrue((self.root / "data" / "state_ready").exists())
        self.assertIn("c1_maker: pausado desde 2026-12-29", self.summary.read_text())
        sent = [item for call in self.webhook.call_args_list for item in call.args[0]]
        self.assertIn({"type": "trend4h_entry", "book": "trend4h"}, sent)
        self.assertFalse(any(str(item.get("type", "")).startswith("c1_maker_") for item in sent))

    def test_weekly_keeps_history_and_marks_paused_books(self):
        self.assertTrue(paper_run.run(self.now))
        weekly = [item for call in self.webhook.call_args_list
                  for item in call.args[0] if item.get("type") == "trend4h_weekly"]
        self.assertEqual(len(weekly), 1)
        books = weekly[0]["books"]
        self.assertEqual(set(books), set(paper.BOOKS))
        c1 = books["c1_maker"]
        self.assertTrue(c1["paused"])
        self.assertEqual(c1["paused_since"], "2026-12-29")
        self.assertEqual(c1["closed_trades"], 2)
        self.assertEqual(c1["cumulative_r"], 0)
        self.assertEqual(c1["win_rate"], 0.5)
        self.assertEqual(c1["open_count"], 0)
        for name in paper_run.PAUSED_BOOKS:
            self.assertTrue(books[name]["paused"])
            self.assertEqual(books[name]["paused_since"], paper_run.PAUSED_BOOKS[name])
        self.assertNotIn("paused", books["trapped_shorts1h"])
        self.assertNotIn("paused_since", books["trapped_shorts1h"])
        self.assertNotIn("paused", books["trend4h"])
        self.assertNotIn("paused_since", books["trend4h"])
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(paper.load_runner()["last_weekly_sent"], paper.iso_week_id(self.now))
        self.assertFalse(paper_run.send_weekly(self.now, self.now_ms, []))

    def test_removing_pause_restores_c1_execution(self):
        with mock.patch.object(paper_run, "PAUSED_BOOKS", {}):
            with mock.patch.object(c1_maker, "run", return_value=(
                    [{"type": "c1_maker_fill", "book": "c1_maker"}], True, "c1_maker ok")) as engine:
                paper.save_runner({"last_weekly_sent": paper.iso_week_id(self.now)})
                self.assertTrue(paper_run.run(self.now))
            engine.assert_called_once_with(
                [{"coin": "AAA", "dex": "main", "mark": 10}], self.now_ms,
                fetch_book=c1_maker.fetch_l2)
            self.assertNotIn("paused", paper_run._weekly_payload(self.now_ms)["books"]["c1_maker"])
        self.trend.assert_called_once()
        self.squeeze.assert_called_once()
        self.webhook.assert_called_once_with([{"type": "trend4h_entry", "book": "trend4h"}, {"type": "c1_maker_fill", "book": "c1_maker"}])

    def test_weekly_payload_reads_history_without_running_the_book(self):
        with mock.patch.object(c1_maker, "run", side_effect=AssertionError("c1_maker ran")):
            payload = paper_run._weekly_payload(self.now_ms)
        c1 = payload["books"]["c1_maker"]
        self.assertTrue(c1["paused"])
        self.assertEqual(c1["paused_since"], "2026-12-29")
        self.assertEqual(c1["closed_trades"], 2)
        self.assertEqual(c1["cumulative_r"], 0)
        self.assertEqual(self.snapshot(), self.before)

    def test_state_scripts_still_keep_c1_maker_history(self):
        root = Path(__file__).resolve().parent
        restore = (root / "scripts" / "restore_state.sh").read_text(encoding="utf-8")
        save = (root / "scripts" / "save_state.sh").read_text(encoding="utf-8")
        workflow = (root / ".github" / "workflows" / "trend4h.yml").read_text(encoding="utf-8")
        self.assertIn("data/c1_maker/open.json", restore)
        self.assertIn("data/c1_maker/trades.csv", restore)
        self.assertIn("c1_maker", save)
        self.assertIn("cron:", workflow)
        self.assertNotIn("if: false", workflow)

    def test_unchanged_paused_run_does_not_mark_state(self):
        expected = paper.latest_closed_open(self.now_ms, paper.FOUR_H_MS)
        for name in ("trend4h", "squeeze4h"):
            book = paper.load_book(name)
            book["last_processed_open_ms"] = expected
            paper.save_book(name, book)
        paper.save_runner({"last_weekly_sent": paper.iso_week_id(self.now)})
        self.research.return_value = (False, [])
        with mock.patch.object(c1_maker, "run", side_effect=AssertionError("c1_maker ran")):
            self.assertTrue(paper_run.run(self.now))
        self.assertFalse((self.root / "data" / "state_ready").exists())
        self.assertEqual(self.snapshot(), self.before)
        self.webhook.assert_not_called()


if __name__ == "__main__":
    unittest.main()
