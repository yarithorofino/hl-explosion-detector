#!/usr/bin/env python3
"""Vigilante de SL. Sin red salvo la prueba en seco, que se lanza aparte."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from seg_guard.decide import close_backoff, empty_memory, guard_already_closed, incident_key, step
from seg_guard.watch import handle
from seg_guard.hl_public import parse_marks, parse_positions
from seg_guard.levels import breached, effective_stop, initial_stop, near_liquidation, trail_fractions
from seg_live.engine import empty_state, run_once
from seg_live.payloads import apply_pair, entry_payload, exit_payload


def wallet(coin="BTC", side=-1, size=1.5, entry=100.0, liq=130.0):
    return {
        "coin": coin,
        "side": side,
        "side_name": "long" if side == 1 else "short",
        "size": size,
        "entry_px": entry,
        "liquidation_px": liq,
    }


def pilot(exit_rule="X2", side=-1, entry=100.0, stop=104.0, atr=2.0, coin="BTC"):
    return {
        "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1",
        "strategy": "MAJ_RV2_SHORT",
        "coin": coin,
        "side": side,
        "side_name": "long" if side == 1 else "short",
        "entry": entry,
        "stop": stop,
        "atr": atr,
        "exit_rule": exit_rule,
        "dry_run": False,
    }


class LevelTests(unittest.TestCase):
    def test_short_stop_shifts_with_the_real_fill(self):
        # Fracción 4/100 = 0,04 sobre la prevista. El fill real es 102.
        stop, frac = initial_stop(-1, 100, 104, 102)
        self.assertAlmostEqual(frac, 0.04)
        self.assertAlmostEqual(stop, 102 * 1.04)

    def test_long_stop_is_below_the_fill(self):
        stop, frac = initial_stop(1, 100, 95, 101)
        self.assertAlmostEqual(frac, 0.05)
        self.assertAlmostEqual(stop, 101 * 0.95)

    def test_x3_trail_matches_the_payload_and_tightens_after_activation(self):
        body, _notes = entry_payload(
            "CODE", side=-1, size=1, entry=100, stop=105, tp=None, atr=2,
            exit_rule="X3",
            execution={"order_type": "market"},
            amount_type="base", leverage=5,
        )
        fractions = trail_fractions(-1, 100, 2, "X3")
        self.assertEqual(
            (body["trailingStop"]["activation"], body["trailingStop"]["execute"]),
            fractions,
        )
        # Aún no bajó 0,5 ATR: manda el stop inicial (2,5 ATR = 5%).
        initial, _frac = initial_stop(-1, 100, 105, 100)
        stop, origin = effective_stop(-1, 100, initial, fractions, 100)
        self.assertEqual(origin, "inicial")
        self.assertAlmostEqual(stop, 105)
        # Bajó a 98: más de 0,5 ATR. Trail = 98 + 0,06*100 = 104, más ceñido que 105.
        stop, origin = effective_stop(-1, 100, initial, fractions, 98)
        self.assertEqual(origin, "trailing")
        self.assertAlmostEqual(stop, 104)

    def test_margin_ignores_a_kiss_and_catches_a_real_break(self):
        self.assertFalse(breached(-1, 104.05, 104))
        self.assertTrue(breached(-1, 104 * 1.001 + 0.01, 104))
        self.assertFalse(breached(1, 95.2, 95))
        self.assertTrue(breached(1, 95 * 0.999 - 0.01, 95))

    def test_near_liquidation_is_five_percent(self):
        self.assertTrue(near_liquidation(100, 96))
        self.assertFalse(near_liquidation(100, 90))
        self.assertFalse(near_liquidation(100, None))


class DecideTests(unittest.TestCase):
    def test_close_waits_sixty_seconds_and_does_not_repeat(self):
        memory = empty_memory()
        book = [pilot()]
        pos = [wallet(entry=100, liq=200)]
        marks = {"BTC": 110}  # muy por encima del stop 104
        first = step(0, pos, book, memory, marks)
        self.assertEqual(first, [])
        second = step(30, pos, book, memory, marks)
        self.assertEqual(second, [])
        third = step(60, pos, book, memory, marks)
        self.assertEqual([a["kind"] for a in third], ["close"])
        self.assertEqual(third[0]["size"], 1.5)
        self.assertAlmostEqual(third[0]["sl"], 104)
        fourth = step(90, pos, book, memory, marks)
        self.assertEqual(fourth, [])
        self.assertEqual(len(memory["closes"]), 1)
        self.assertTrue(guard_already_closed(memory["closes"], book[0]))

    def test_a_spike_that_comes_back_does_not_close(self):
        memory = empty_memory()
        book = [pilot()]
        pos = [wallet(liq=200)]
        step(0, pos, book, memory, {"BTC": 110})
        step(40, pos, book, memory, {"BTC": 100})
        actions = step(80, pos, book, memory, {"BTC": 110})
        self.assertEqual(actions, [])

    def test_a_failed_close_retries_with_backoff_and_alerts_once(self):
        memory = empty_memory()
        book = [pilot()]
        pos = [wallet(entry=100, liq=200)]
        step(0, pos, book, memory, {"BTC": 110})
        step(30, pos, book, memory, {"BTC": 110})
        actions = step(60, pos, book, memory, {"BTC": 110})
        self.assertEqual(actions[0]["kind"], "close")
        alerts = []
        with patch("seg_guard.watch.post_wt", side_effect=RuntimeError("HTTP 503")), \
                patch("seg_guard.watch.post_alert", side_effect=lambda ev: alerts.append(ev) or "ok"), \
                patch("seg_guard.watch.append_event"), \
                patch("seg_guard.watch.save_memory"), \
                patch("seg_guard.watch._pair_cfg", return_value={"include_pair": False}):
            handle(actions, memory, dry_run=False, codes={"BTC": {"exit_short": "CODIGO"}}, now=60)
            key = incident_key("BTC", "short", 100)
            self.assertFalse(memory["incidents"][key]["close_sent"])
            self.assertEqual(memory["closes"], [])
            self.assertEqual(close_backoff(1), 30)
            self.assertEqual(step(70, pos, book, memory, {"BTC": 110}), [])
            again = step(90, pos, book, memory, {"BTC": 110})
            self.assertEqual(again[0]["kind"], "close")
            handle(again, memory, dry_run=False, codes={"BTC": {"exit_short": "CODIGO"}}, now=90)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["type"], "sl_close_failed")
        self.assertNotIn("CODIGO", json.dumps(alerts[0]))

    def test_still_open_two_minutes_later_alerts_once(self):
        memory = empty_memory()
        book = [pilot()]
        pos = [wallet(liq=200)]
        step(0, pos, book, memory, {"BTC": 110})
        step(60, pos, book, memory, {"BTC": 110})
        quiet = step(120, pos, book, memory, {"BTC": 110})
        self.assertEqual(quiet, [])
        alert = step(180, pos, book, memory, {"BTC": 110})
        self.assertEqual([a["type"] for a in alert], ["sl_close_failed"])
        again = step(240, pos, book, memory, {"BTC": 110})
        self.assertEqual(again, [])

    def test_orphan_waits_and_alerts_once(self):
        memory = empty_memory()
        pos = [wallet(coin="DOGE", liq=1)]
        self.assertEqual(step(0, pos, [], memory, {"DOGE": 0.2}), [])
        self.assertEqual(step(500, pos, [], memory, {"DOGE": 0.2}), [])
        alert = step(600, pos, [], memory, {"DOGE": 0.2})
        self.assertEqual(alert[0]["type"], "orphan_position")
        self.assertEqual(step(700, pos, [], memory, {"DOGE": 0.2}), [])

    def test_api_down_alerts_once_until_it_recovers(self):
        memory = empty_memory()
        self.assertEqual(step(0, [], [], memory, {}, api_ok=False), [])
        down = step(180, [], [], memory, {}, api_ok=False)
        self.assertEqual(down[0]["type"], "guard_down")
        self.assertEqual(step(200, [], [], memory, {}, api_ok=False), [])
        step(201, [], [], memory, {}, api_ok=True)
        self.assertEqual(step(202, [], [], memory, {}, api_ok=False), [])
        again = step(202 + 180, [], [], memory, {}, api_ok=False)
        self.assertEqual(again[0]["type"], "guard_down")

    def test_near_liquidation_alerts_once(self):
        memory = empty_memory()
        book = [pilot()]
        pos = [wallet(entry=100, liq=104)]
        marks = {"BTC": 100}  # no está en el stop (104); sí cerca de liquidar
        alert = step(0, pos, book, memory, marks)
        self.assertEqual([a["type"] for a in alert], ["near_liquidation"])
        self.assertEqual(step(30, pos, book, memory, marks), [])

    def test_x3_uses_the_tighter_trail(self):
        memory = empty_memory()
        book = [pilot(exit_rule="X3", entry=100, stop=105, atr=2)]
        pos = [wallet(entry=100, liq=200)]
        # Primero el precio baja y activa el trail (stop 104). Luego vuelve a 104,2.
        step(0, pos, book, memory, {"BTC": 98})
        actions = step(0, pos, book, memory, {"BTC": 104.2})
        self.assertEqual(actions, [])
        actions = step(60, pos, book, memory, {"BTC": 104.2})
        self.assertEqual(actions[0]["kind"], "close")
        self.assertAlmostEqual(actions[0]["sl"], 104)


class ParseTests(unittest.TestCase):
    def test_empty_account_and_mark(self):
        self.assertEqual(parse_positions({"assetPositions": [], "marginSummary": {"accountValue": "0.0"}}), [])
        marks = parse_marks([
            {"universe": [{"name": "BTC"}]},
            [{"markPx": "45281.0"}],
        ])
        self.assertEqual(marks["BTC"], 45281.0)

    def test_signed_size(self):
        raw = {"assetPositions": [{"position": {
            "coin": "ETH", "szi": "-1.25", "entryPx": "3000", "liquidationPx": "3600",
        }}]}
        got = parse_positions(raw)
        self.assertEqual(got[0]["side_name"], "short")
        self.assertEqual(got[0]["size"], 1.25)


class GuardPairTests(unittest.TestCase):
    def test_close_uses_the_same_pair_as_the_engine(self):
        cfg = json.loads((Path(__file__).resolve().parent / "seg_live" / "config.json").read_text())
        body = exit_payload("SECRETO", size=2, amount_type="base")
        apply_pair(body, "kSHIB", cfg)
        self.assertEqual(body["pair"], "KSHIB-USDC")
        self.assertNotIn("SECRETO", dumps_redacted(body))


def dumps_redacted(body):
    from seg_live.payloads import dumps
    return dumps(body)


class CoordinationTests(unittest.TestCase):
    def test_engine_does_not_send_another_close(self):
        now = datetime(2026, 12, 15, 16, 3, tzinfo=timezone.utc)
        sig_time = pd.Timestamp(now - timedelta(hours=1, minutes=3))
        idx = pd.DatetimeIndex([sig_time], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        state = empty_state()
        state["positions"] = [{
            "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1",
            "strategy": "MAJ_RV2_SHORT",
            "segment": "majors",
            "tf": "1h",
            "exit_rule": "X2",
            "coin": "BTC",
            "side": -1,
            "side_name": "short",
            "signal_time": sig_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entry": 100.0,
            "stop": 104.0,
            "tp": 92.0,
            "atr": 2.0,
            "size": 1.0,
            "risk_usd": 4.5,
            "dry_run": False,
            "fill_status": "mercado",
            "order_type": "market",
        }]
        closed = {
            "open": False, "exit": 100.0, "exit_reason": "tiempo",
            "exit_time": now, "r": -0.2, "stop_actual": 104.0,
        }

        def boom(body, coin=None):
            raise AssertionError("no se debe reenviar el cierre")

        with patch("seg_live.engine.manage_open", return_value=closed):
            result = run_once(
                frames={"BTC": {"1h": frame}},
                forming=None,
                now=now,
                state=state,
                dry_run=False,
                sender=boom,
                codes={"BTC": {"exit_short": "SECRETO"}},
                guard_closes=[{"event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1", "coin": "BTC"}],
                open_coins={"BTC"},
            )
        self.assertEqual(result["payloads"], [])
        self.assertTrue(any("vigilante" in line for line in result["logs"]))
        self.assertNotIn("SECRETO", "\n".join(result["logs"]))


class UrlTests(unittest.TestCase):
    def test_one_url_covers_every_coin_unless_overridden(self):
        import os
        from seg_live.urls import webhook_url
        os.environ["WT_WEBHOOK_URL"] = "https://wtalerts.example/bot/other"
        os.environ.pop("WT_WEBHOOK_URLS", None)
        self.assertEqual(webhook_url("BTC"), "https://wtalerts.example/bot/other")
        self.assertEqual(webhook_url("kPEPE"), webhook_url("ATOM"))
        os.environ["WT_WEBHOOK_URLS"] = json.dumps({"BTC": "https://wtalerts.example/bot/other/btc", "*": "https://wtalerts.example/bot/other"})
        self.assertEqual(webhook_url("BTC"), "https://wtalerts.example/bot/other/btc")
        self.assertEqual(webhook_url("kBONK"), "https://wtalerts.example/bot/other")
        os.environ.pop("WT_WEBHOOK_URL", None)
        os.environ.pop("WT_WEBHOOK_URLS", None)


if __name__ == "__main__":
    unittest.main()
