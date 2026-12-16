"""Horario del piloto y freno del vigilante. Sin red."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from seg_live.engine import empty_state, run_once
from seg_live.run import _error_publico
from seg_live.schedule import bar_key, due_from_file, engine_due, remember_hour, should_chain

ROOT = Path(__file__).resolve().parent


class ScheduleTests(unittest.TestCase):
    def test_bar_key_uses_the_closed_hour(self):
        late = datetime(2026, 12, 16, 7, 37, tzinfo=timezone.utc)
        early = datetime(2026, 12, 16, 8, 2, tzinfo=timezone.utc)
        self.assertEqual(bar_key(late), "2026-12-16T07:00:00Z")
        self.assertEqual(bar_key(early), "2026-12-16T07:00:00Z")

    def test_engine_window_is_once_per_hour_and_misses_the_backup_crons(self):
        hour = datetime(2026, 12, 16, 7, 4, tzinfo=timezone.utc)
        self.assertIsNone(engine_due(hour, []))
        opened = hour.replace(minute=5)
        key = engine_due(opened, [])
        self.assertEqual(key, bar_key(opened))
        self.assertIsNone(engine_due(opened, [key]))
        self.assertIsNone(engine_due(hour.replace(minute=16), []))
        self.assertIsNone(engine_due(hour.replace(minute=42), []))

    def test_short_turn_does_not_chain(self):
        self.assertFalse(should_chain(70, 600, ""))
        self.assertFalse(should_chain(599, 600, "0"))
        self.assertTrue(should_chain(600, 600, ""))
        self.assertTrue(should_chain(345 * 60, 600, "0"))
        self.assertFalse(should_chain(345 * 60, 600, "1"))
        self.assertFalse(should_chain(345 * 60, 600, "true"))

    def test_remember_hour_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "engine_hours.json")
            now = datetime(2026, 12, 16, 7, 10, tzinfo=timezone.utc)
            self.assertEqual(due_from_file(path, now), bar_key(now))
            remember_hour(path, bar_key(now))
            remember_hour(path, bar_key(now))
            self.assertIsNone(due_from_file(path, now))
            saved = json.loads(Path(path).read_text(encoding="utf-8"))
            self.assertEqual(saved, [bar_key(now)])

    def test_saved_bar_on_disk_skips_a_new_entry(self):
        now = datetime(2026, 12, 16, 7, 37, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            disk = empty_state()
            disk["bars_done"] = [bar_key(now)]
            (Path(tmp) / "state.json").write_text(json.dumps(disk), encoding="utf-8")
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}):
                with patch("seg_live.engine.collect_signals", return_value=[{"event_id": "x"}]):
                    result = run_once(
                        frames={},
                        forming={},
                        now=now,
                        state=empty_state(),
                        dry_run=True,
                    )
        self.assertEqual(result["payloads"], [])
        self.assertTrue(any("ya procesada" in line for line in result["logs"]))

    def test_error_text_keeps_the_message_and_drops_urls_and_secrets(self):
        secret = "https://hooks.example/bot/codigo-privado-123456"
        with patch.dict(os.environ, {"WT_WEBHOOK_URL": secret}):
            exc = RuntimeError(
                "Hyperliquid no respondió: timeout en https://api.hyperliquid.xyz/info "
                + secret
            )
            text = _error_publico(exc)
        self.assertIn("RuntimeError", text)
        self.assertIn("Hyperliquid no respondió", text)
        self.assertNotIn("http", text)
        self.assertNotIn("codigo-privado", text)
        self.assertNotIn(secret, text)

    def test_workflows_install_pandas_and_do_not_force_push(self):
        guard = (ROOT / ".github/workflows/seg_guard.yml").read_text(encoding="utf-8")
        live = (ROOT / ".github/workflows/seg_live.yml").read_text(encoding="utf-8")
        shell = (ROOT / "scripts/seg_guard_run.sh").read_text(encoding="utf-8")
        self.assertIn("pandas", guard)
        self.assertIn('cron: "42 * * * *"', live)
        self.assertIn('cron: "55 * * * *"', live)
        self.assertNotIn('cron: "3 * * * *"', live)
        self.assertIn("should_chain", shell)
        self.assertIn("seg_live_run.sh", shell)
        for name in ("seg_live_save_state.sh", "seg_guard_save_state.sh"):
            body = (ROOT / "scripts" / name).read_text(encoding="utf-8")
            self.assertNotIn("--force", body)
            self.assertNotIn("force-with-lease", body)


if __name__ == "__main__":
    unittest.main()
