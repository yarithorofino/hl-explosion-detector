#!/usr/bin/env python3
"""Piloto seg_v1. Sin red y sin webhook: paridad con el paper, tamaño, topes e idempotencia."""
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from seg_live.book import frame, levels_from_entry, manage_open, pending_signal, r_multiple, side_costs, simulate
from seg_live.engine import (
    _book,
    _iso,
    apply_kill_reset,
    drawdown_r,
    empty_state,
    ensure_kill,
    late_block_reason,
    run_once,
)
from seg_live.run import call_and_persist
from seg_live.state_io import merge_into, merge_live, merge_state_file, migrate_state
from seg_live.maker import chase_fill
from seg_live.payloads import apply_pair, code_status, dumps, entry_payload, exit_payload, pair_checklist, pair_code
from seg_live.schedule import bar_key
from seg_live.sizing import isolated_leverage, round_size, size_position
from seg_live.spec import EXCLUDED, EXITS, PILOT, all_coins


def walk(n=900, seed=4):
    rng = np.random.default_rng(seed)
    ret = rng.normal(0.0002, 0.012, n)
    close = 100 * np.exp(np.cumsum(ret))
    open_ = np.empty(n)
    open_[0] = close[0]
    open_[1:] = close[:-1]
    # Cuerpo y volumen grandes cada cierto tramo, para que RelVol tenga algo que ver.
    vol = rng.uniform(8, 16, n)
    for i in range(40, n, 23):
        vol[i] = 400
        close[i] = open_[i] * 0.96
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.004, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.004, n))
    fr = np.zeros(n)
    fr[::8] = 0.00008
    fr[180] = 0.004
    fr[420] = 0.006
    fr[640] = -0.004
    idx = pd.date_range("2026-08-01", periods=n, freq="h", tz="UTC")
    df = pd.DataFrame(
        {"o": open_, "h": high, "l": low, "c": close, "v": vol, "qv": vol * close, "fr": fr},
        index=idx,
    )
    return df


def frame_for(spec, raw):
    _sid, seg, tf, regla, side, filt, ex = spec
    d = raw if tf == "1h" else frame(raw, "4h", raw["fr"])
    return d


class SignalParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = walk()

    def test_pilot_is_the_eight_and_not_the_excluded(self):
        ids = [row[0] for row in PILOT]
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 8)
        for name in EXCLUDED:
            self.assertNotIn(name, ids)

    def test_pending_signal_matches_the_replayed_book(self):
        """La señal que el piloto mandaría al cierre es la que el paper anota al tener la vela siguiente."""
        total = 0
        for spec in PILOT:
            sid, seg, tf, regla, side, filt, ex = spec
            d = frame_for(spec, self.raw)
            start = d.index[0]
            trades = simulate(sid, seg, tf, regla, side, filt, ex, "BTC", d, start=start)
            total += len([t for t in trades if not t["open"]])
            entries = {t["i"] for t in trades}
            for i in sorted(entries):
                if i >= len(d) - 1:
                    continue
                pend = pending_signal(sid, seg, tf, regla, side, filt, ex, "BTC", d.iloc[: i + 1], start=start)
                self.assertIsNotNone(pend, f"{sid} no ve la entrada de la vela {i}")
                self.assertEqual(pend["signal_time"], d.index[i])
                self.assertEqual(pend["event_id"], f"seg_v1:{sid}:BTC:{int(d.index[i].timestamp() * 1000)}")
            quiet = next((i for i in range(150, len(d) - 1, 19) if i not in entries), None)
            if quiet is not None:
                pend = pending_signal(sid, seg, tf, regla, side, filt, ex, "BTC", d.iloc[: quiet + 1], start=start)
                self.assertIsNone(pend, f"{sid} inventa una entrada en la vela {quiet}")
            for trade in trades:
                if trade["open"]:
                    continue
                managed = manage_open(
                    {
                        "signal_time": trade["signal_time"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "entry": trade["entry"],
                        "atr": trade["atr"],
                        "side": trade["side"],
                        "exit_rule": trade["exit_rule"],
                        "tf": trade["tf"],
                        "segment": trade["segment"],
                    },
                    d,
                )
                self.assertFalse(managed["open"])
                self.assertEqual(managed["exit_reason"], trade["exit_reason"])
                self.assertAlmostEqual(managed["exit"], trade["exit"], places=8)
                self.assertAlmostEqual(managed["r"], trade["r"], places=6)
                lv = levels_from_entry(trade["side"], trade["entry"], trade["atr"], trade["exit_rule"])
                self.assertAlmostEqual(lv["stop"], trade["stop"], places=8)
                if trade["tp"] is None:
                    self.assertIsNone(lv["tp"])
                else:
                    self.assertAlmostEqual(lv["tp"], trade["tp"], places=8)
        self.assertGreater(total, 0)

    def test_stop_is_checked_before_the_target_on_the_entry_bar(self):
        # Corto. En la propia vela de entrada el máximo toca el stop: se sale al stop, no al peor precio.
        side, entry, atr, ex = -1, 100.0, 2.0, "X2"
        ksl, tpx, _trl, _maxb = EXITS[ex]
        stop = entry - side * ksl * atr
        self.assertAlmostEqual(stop, 104.0)
        O = np.array([0, 100, 103], dtype=float)
        H = np.array([0, 100, 105], dtype=float)
        L = np.array([0, 100, 101], dtype=float)
        C = np.array([0, 100, 102], dtype=float)
        from seg_live.book import _walk

        x, reason, k, _s = _walk(side, 1, entry, atr, ex, O, H, L, C)
        self.assertEqual(reason, "sl")
        self.assertEqual(k, 2)
        self.assertAlmostEqual(x, 104.0)

    def test_time_exit_uses_the_close_of_the_last_allowed_bar(self):
        from seg_live.book import _walk

        n = 30
        O = np.full(n, 100.0)
        H = np.full(n, 100.4)
        L = np.full(n, 99.6)
        C = np.full(n, 100.2)
        # X1 dura 24 velas. La entrada es la vela 1; la salida cae en la vela 1+24 = 25.
        x, reason, k, _s = _walk(1, 1, 100.0, 1.0, "X1", O, H, L, C)
        self.assertEqual(reason, "tiempo")
        self.assertEqual(k, 25)
        self.assertAlmostEqual(x, 100.2)


class SizingTests(unittest.TestCase):
    def test_risk_is_four_and_a_half_dollars_per_r(self):
        sized, why = size_position(
            100, 90,
            risk_usd=4.5, capital_usd=300, max_leverage=5,
            sz_decimals=2, min_notional=10,
        )
        self.assertIsNone(why)
        self.assertAlmostEqual(sized["size"], 0.45)
        self.assertAlmostEqual(sized["risk_usd"], 4.5)
        self.assertFalse(sized["capped"])

    def test_floors_to_exchange_decimals(self):
        self.assertEqual(round_size(1.239, 2), 1.23)
        self.assertEqual(round_size(0.2, 0), 0.0)

    def test_leverage_cap_shrinks_the_size(self):
        sized, why = size_position(
            100, 100.2,
            risk_usd=4.5, capital_usd=300, max_leverage=5,
            sz_decimals=1, min_notional=10,
        )
        self.assertIsNone(why)
        self.assertTrue(sized["capped"])
        self.assertAlmostEqual(sized["notional"], 1500)
        self.assertLess(sized["risk_usd"], 4.5)
        self.assertLessEqual(sized["leverage"], 5 + 1e-9)

    def test_wide_stop_lowers_isolated_leverage_below_the_coin_cap(self):
        # MID_KMR_SHORT, stop 15,9 % en una moneda cuyo máximo es 10x.
        lev = isolated_leverage(0.159, 10, 5)
        self.assertEqual(lev, 3)
        mmr = 1 / 20
        self.assertGreater(1 / lev - mmr, 1.5 * 0.159)
        self.assertIsNone(isolated_leverage(0.70, 5, 5))

    def test_coin_leverage_can_be_tighter_than_five(self):
        sized, why = size_position(
            100, 100.2,
            risk_usd=4.5, capital_usd=300, max_leverage=5,
            sz_decimals=1, min_notional=10, coin_max_leverage=3,
        )
        self.assertIsNone(why)
        self.assertAlmostEqual(sized["notional"], 900)

    def test_skip_when_it_rounds_to_zero_or_is_too_small(self):
        sized, why = size_position(
            100, 1, risk_usd=4.5, capital_usd=300, max_leverage=5,
            sz_decimals=0, min_notional=10,
        )
        self.assertIsNone(sized)
        self.assertIn("cero", why)
        sized, why = size_position(
            1, 0.5, risk_usd=4.5, capital_usd=300, max_leverage=5,
            sz_decimals=2, min_notional=10,
        )
        self.assertIsNone(sized)
        self.assertIn("mínimo", why)


class ChaseTests(unittest.TestCase):
    def test_long_fills_at_the_signal_when_price_trades_back(self):
        filled, px = chase_fill(1, 100, [(100, 100.2, 99.8, 100.1)], 0.0025)
        self.assertTrue(filled)
        self.assertAlmostEqual(px, 100)

    def test_long_misses_when_price_runs_past_the_chase(self):
        filled, px = chase_fill(1, 100, [(101, 102, 100.5, 101.5)], 0.0025)
        self.assertFalse(filled)
        self.assertIsNone(px)

    def test_long_fills_after_a_small_chase(self):
        filled, px = chase_fill(1, 100, [(100.1, 100.15, 100.05, 100.12)], 0.0025)
        self.assertTrue(filled)
        self.assertAlmostEqual(px, 100.1)

    def test_short_misses_a_dump_beyond_the_chase(self):
        filled, _px = chase_fill(-1, 100, [(99, 99.4, 98.5, 99)], 0.0025)
        self.assertFalse(filled)


def _bar(ts, price=100.0):
    idx = pd.DatetimeIndex([ts], tz="UTC")
    return pd.DataFrame({"o": [price], "h": [price], "l": [price], "c": [price], "v": [1.0]}, index=idx)


def _signal(coin, sid, ts, tf="1h"):
    return {
        "strategy": sid,
        "segment": "majors",
        "tf": tf,
        "rule": "x",
        "filter": None,
        "exit_rule": "X1",
        "coin": coin,
        "side": -1,
        "side_name": "short",
        "i": 0,
        "signal_time": ts,
        "atr": 1.0,
        "ksl": 1.5,
        "tpx": 1.5,
        "event_id": f"seg_v1:{sid}:{coin}:{int(pd.Timestamp(ts).timestamp() * 1000)}",
    }


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 14, 15, 3, tzinfo=timezone.utc)
        self.sig_time = pd.Timestamp(self.now - timedelta(hours=1, minutes=3))
        self.frames = {}
        for coin in ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX"):
            self.frames[coin] = {"1h": _bar(self.sig_time, 100.0)}

    def _run(self, signals, state=None, **kw):
        state = empty_state() if state is None else state
        with patch("seg_live.engine.collect_signals", return_value=signals):
            return run_once(
                frames=self.frames,
                forming=None,
                now=self.now,
                state=state,
                dry_run=kw.get("dry_run", True),
                paused=kw.get("paused", False),
                kill_reset=kw.get("kill_reset", ""),
                codes=kw.get("codes"),
                sz=kw.get("sz", {coin: {"szDecimals": 5, "maxLeverage": 40} for coin in self.frames}),
                sender=kw.get("sender"),
                config=kw.get("config"),
            )

    def test_dry_run_logs_the_payload_without_posting_or_leaking_the_code(self):
        sent = []

        def sender(body, coin=None):
            sent.append(body)

        sig = _signal("BTC", "MAJ_RV2_SHORT", self.sig_time)
        result = self._run([sig], sender=sender, codes={"BTC": {"enter_short": "SECRETO-ENTRADA"}})
        self.assertEqual(sent, [])
        self.assertEqual(len(result["payloads"]), 1)
        body = result["payloads"][0]["body"]
        self.assertEqual(body["code"], "SECRETO-ENTRADA")
        self.assertTrue(result["payloads"][0]["dry_run"])
        text = "\n".join(result["logs"])
        self.assertIn("DRY_RUN", text)
        self.assertNotIn("SECRETO-ENTRADA", text)
        self.assertIn("***", text)
        self.assertEqual(len(result["state"]["positions"]), 1)
        self.assertTrue(result["state"]["positions"][0]["dry_run"])

    def test_second_run_does_not_send_the_same_entry(self):
        sig = _signal("BTC", "MAJ_RV2_SHORT", self.sig_time)
        first = self._run([sig])
        second = self._run([sig], state=first["state"])
        self.assertEqual(second["payloads"], [])
        self.assertEqual(len(second["state"]["positions"]), 1)
        self.assertTrue(any("ya procesada" in line for line in second["logs"]))
        self.assertIn(bar_key(self.now), second["state"]["bars_done"])

    def test_a_done_bar_still_sends_the_exit(self):
        state = empty_state()
        state["bars_done"] = [bar_key(self.now)]
        state["positions"] = [{
            "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1",
            "strategy": "MAJ_RV2_SHORT",
            "segment": "majors",
            "tf": "1h",
            "exit_rule": "X2",
            "coin": "BTC",
            "side": -1,
            "side_name": "short",
            "signal_time": self.sig_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entry": 100.0,
            "stop": 110.0,
            "tp": 80.0,
            "atr": 5.0,
            "size": 0.2,
            "risk_usd": 4.5,
            "dry_run": False,
            "fill_status": "mercado",
            "order_type": "market",
        }]
        closed = {
            "open": False,
            "exit": 100.0,
            "exit_reason": "tiempo",
            "exit_time": self.now,
            "r": -0.4,
            "stop_actual": 110.0,
        }
        with patch("seg_live.engine.manage_open", return_value=closed):
            result = self._run(
                [_signal("ETH", "MAJ_ICHI1H_SHORT", self.sig_time)],
                state=state,
                dry_run=False,
                codes={"BTC": {"exit_short": "SALIDA"}, "ETH": {"enter_short": "ENTRADA"}},
                sender=lambda body, coin=None: None,
            )
        self.assertEqual([p["kind"] for p in result["payloads"]], ["exit"])
        self.assertTrue(any("ya procesada" in line for line in result["logs"]))

    def test_caps_skip_the_seventh_and_a_second_signal_on_the_same_coin(self):
        coins = ["BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX"]
        signals = [_signal(coin, "MAJ_ICHI1H_SHORT", self.sig_time) for coin in coins]
        signals.append(_signal("BTC", "MAJ_RV2_SHORT", self.sig_time))
        result = self._run(signals)
        self.assertEqual(len(result["state"]["positions"]), 6)
        text = "\n".join(result["logs"])
        self.assertIn("tope de 6", text)
        self.assertIn("ya hay una posición en la moneda", text)

    def test_kill_switch_blocks_entries_and_still_manages_the_exit(self):
        state = empty_state()
        state["realized_r"] = -10.0
        state["peak_usd"] = 0.0
        state["realized_usd"] = -73.5
        state["positions"] = [{
            "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1",
            "strategy": "MAJ_RV2_SHORT",
            "segment": "majors",
            "tf": "1h",
            "exit_rule": "X2",
            "coin": "BTC",
            "side": -1,
            "side_name": "short",
            "signal_time": self.sig_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entry": 100.0,
            "stop": 110.0,
            "tp": 80.0,
            "atr": 5.0,
            "size": 0.2,
            "risk_usd": 4.5,
            "dry_run": False,
            "fill_status": "mercado",
            "order_type": "market",
        }]
        closed = {
            "open": False,
            "exit": 100.0,
            "exit_reason": "tiempo",
            "exit_time": self.now,
            "r": -0.4,
            "stop_actual": 110.0,
        }
        with patch("seg_live.engine.manage_open", return_value=closed):
            result = self._run(
                [_signal("ETH", "MAJ_ICHI1H_SHORT", self.sig_time)],
                state=state,
                dry_run=False,
                codes={"BTC": {"exit_short": "SECRETO-SALIDA"}, "ETH": {"enter_short": "SECRETO-ENTRADA"}},
                sender=lambda body, coin=None: None,
            )
        kinds = [p["kind"] for p in result["payloads"]]
        self.assertEqual(kinds, ["exit"])
        self.assertNotIn("SECRETO-SALIDA", "\n".join(result["logs"]))
        self.assertTrue(result["state"]["kill_latched"])
        self.assertEqual(result["state"]["positions"], [])
        self.assertTrue(any("KILL SWITCH" in line for line in result["logs"]))
        self.assertTrue(any("kill switch activo" in line for line in result["logs"]))

    def test_pause_blocks_entries_only(self):
        result = self._run([_signal("BTC", "MAJ_RV2_SHORT", self.sig_time)], paused=True)
        self.assertEqual(result["payloads"], [])
        self.assertTrue(any("pausa manual" in line for line in result["logs"]))

    def test_reset_token_clears_the_latch(self):
        state = empty_state()
        state["realized_r"] = -12
        state["kill_latched"] = True
        state["kill_reset_token"] = "uno"
        result = self._run(
            [_signal("BTC", "MAJ_RV2_SHORT", self.sig_time)],
            state=state,
            kill_reset="dos",
        )
        self.assertFalse(result["state"]["kill_latched"])
        self.assertEqual(len(result["state"]["positions"]), 1)
        self.assertAlmostEqual(result["state"]["baseline_r"], -12)

    def test_maker_miss_with_cancel_frees_the_slot_and_is_logged(self):
        state = empty_state()
        state["positions"] = [{
            "event_id": "seg_v1:MEM_RSI_SHORT:DOGE:9",
            "strategy": "MEM_RSI_SHORT",
            "segment": "memes",
            "tf": "1h",
            "exit_rule": "X3",
            "coin": "DOGE",
            "side": -1,
            "side_name": "short",
            "signal_time": "2026-12-14T13:00:00Z",
            "entry": 0.1,
            "stop": 0.11,
            "tp": None,
            "atr": 0.004,
            "size": 100.0,
            "risk_usd": 4.5,
            "signal_close": 0.1,
            "chase": 0.0025,
            "after_max_attempts": "cancel",
            "order_type": "best_bid_ask_limit",
            "fill_status": "pendiente",
            "dry_run": True,
        }]
        # El precio se va a la baja más allá del 0,25%: un corto post-only no vende.
        windows = {"seg_v1:MEM_RSI_SHORT:DOGE:9": [(0.099, 0.0994, 0.098, 0.099)]}
        result = run_once(
            frames={"DOGE": {"1h": _bar(self.sig_time, 0.1)}},
            forming=None,
            now=self.now,
            state=state,
            dry_run=True,
            minute_windows=windows,
        )
        self.assertEqual(result["state"]["positions"], [])
        self.assertEqual(result["fills"][0]["resultado"], "miss")
        self.assertTrue(any(line.startswith("miss ") for line in result["logs"]))

    def test_inferred_stop_does_not_send_a_second_close(self):
        state = empty_state()
        state["positions"] = [{
            "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:2",
            "strategy": "MAJ_RV2_SHORT",
            "segment": "majors",
            "tf": "1h",
            "exit_rule": "X2",
            "coin": "BTC",
            "side": -1,
            "side_name": "short",
            "signal_time": self.sig_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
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
            "open": False, "exit": 104.0, "exit_reason": "sl",
            "exit_time": self.now, "r": -1.0, "stop_actual": 104.0,
        }
        with patch("seg_live.engine.manage_open", return_value=closed):
            result = self._run([], state=state, dry_run=False, sender=lambda body, coin=None: (_ for _ in ()).throw(AssertionError("no")))
        self.assertEqual(result["payloads"], [])
        self.assertAlmostEqual(result["state"]["realized_r"], -1.0)
        self.assertTrue(any("cierre inferido" in line for line in result["logs"]))


class ConfigTests(unittest.TestCase):
    def test_every_pilot_strategy_has_an_execution_default(self):
        cfg = json.loads((Path(__file__).resolve().parent / "seg_live" / "config.json").read_text())
        ids = [row[0] for row in PILOT]
        self.assertEqual(set(cfg["execution"]), set(ids))
        for sid in ids:
            kind = cfg["execution"][sid]["order_type"]
            self.assertIn(kind, ("market", "best_bid_ask_limit"))
            self.assertIn(cfg["execution"][sid]["after_max_attempts"], ("market", "cancel"))
        self.assertAlmostEqual(cfg["capital_usd"] * cfg["risk_pct"], 1.05)
        self.assertEqual(cfg["risk_pct"], 0.0035)
        self.assertEqual(cfg["max_positions"], 6)
        self.assertEqual(cfg["kill_dd_r"], -70)
        self.assertEqual(cfg["warn_dd_r"], -45)
        self.assertIsNone(cfg["derisk_dd_r"])
        self.assertEqual(cfg["min_notional_usd"], 11)


class PairMapTests(unittest.TestCase):
    def test_all_pilot_coins_use_the_cabinet_pair(self):
        cfg = json.loads((Path(__file__).resolve().parent / "seg_live" / "config.json").read_text())
        self.assertTrue(cfg["include_pair"])
        self.assertEqual(cfg["pair_field"], "pair")
        coins = all_coins()
        self.assertEqual(len(coins), 30)
        self.assertEqual(set(cfg["pair_codes"]), set(coins))
        for coin in coins:
            expected = f"{coin.upper()}-USDC"
            self.assertEqual(pair_code(coin, cfg["pair_codes"]), expected)
            self.assertEqual(cfg["pair_codes"][coin], expected)
        self.assertEqual(cfg["pair_codes"]["kPEPE"], "KPEPE-USDC")
        self.assertEqual(cfg["pair_codes"]["kBONK"], "KBONK-USDC")
        self.assertEqual(cfg["pair_codes"]["kSHIB"], "KSHIB-USDC")
        self.assertEqual(cfg["pair_codes"]["kFLOKI"], "KFLOKI-USDC")

    def test_entry_and_exit_carry_the_pair(self):
        cfg = json.loads((Path(__file__).resolve().parent / "seg_live" / "config.json").read_text())
        entry, _notes = entry_payload(
            "SECRETO-ENTRADA",
            side=-1, size=1, entry=100, stop=104, tp=92, atr=2,
            exit_rule="X2",
            execution={"order_type": "market"},
            amount_type="base", leverage=5,
        )
        exit_body = exit_payload("SECRETO-SALIDA", size=1, amount_type="base")
        apply_pair(entry, "kPEPE", cfg)
        apply_pair(exit_body, "kBONK", cfg)
        self.assertEqual(entry["pair"], "KPEPE-USDC")
        self.assertEqual(exit_body["pair"], "KBONK-USDC")
        text = dumps(entry) + dumps(exit_body)
        self.assertNotIn("SECRETO", text)
        self.assertIn("KPEPE-USDC", text)

    def test_dry_log_lists_codes_without_revealing_them(self):
        secret = "ENTER-LONG_HYPERLIQUID_MULTIPLE-PAIRS_BOT_1H_" + "a" * 16
        codes = {"BTC": {"enter_long": secret, "enter_short": secret, "exit_long": secret, "exit_short": secret}}
        lines = pair_checklist(codes, all_coins(), {"BTC": "BTC-USDC", "kPEPE": "KPEPE-USDC"})
        self.assertEqual(len(lines), 30)
        btc = next(line for line in lines if line.startswith("par BTC "))
        pepe = next(line for line in lines if line.startswith("par kPEPE "))
        self.assertIn("BTC-USDC", btc)
        self.assertIn("códigos=sí", btc)
        self.assertIn("KPEPE-USDC", pepe)
        self.assertIn("códigos=no", pepe)
        blob = "\n".join(lines)
        self.assertNotIn(secret, blob)
        self.assertNotIn("MULTIPLE-PAIRS", blob)
        self.assertEqual(code_status(codes, "BTC"), "sí")


class PayloadSnapshotTests(unittest.TestCase):
    def test_entry_and_exit_json(self):
        execution = {
            "order_type": "best_bid_ask_limit",
            "post_only": True,
            "max_attempts": 3,
            "max_chase_distance": 0.0025,
            "after_max_attempts": "market",
        }
        body, notes = entry_payload(
            "CODE",
            side=-1,
            size=1.25,
            entry=100,
            stop=104,
            tp=92,
            atr=2,
            exit_rule="X2",
            execution=execution,
            amount_type="base",
            leverage=5,
        )
        self.assertEqual(notes, [])
        self.assertEqual(body, {
            "code": "CODE",
            "orderType": "best_bid_ask_limit",
            "amountPerTradeType": "base",
            "amountPerTrade": 1.25,
            "leverage": 5,
            "stopLoss": {"priceDeviation": 0.04},
            "stopLossOrderType": "market",
            "placeConditionalOrdersOnExchange": True,
            "reduceOnly": False,
            "orderTypeSettings": {
                "postOnly": True,
                "maxAttempts": 3,
                "afterMaxAttemptsReached": "market",
                "maxChaseDistance": 0.0025,
            },
            "takeProfits": [{"priceDeviation": 0.08, "portfolio": 1}],
            "takeProfitOrderType": "best_bid_ask_limit",
        })
        self.assertNotIn("CODE", dumps(body))
        exit_body = exit_payload("CODE", size=1.25, amount_type="base")
        self.assertEqual(exit_body, {
            "code": "CODE",
            "orderType": "market",
            "reduceOnly": True,
            "amountPerTradeType": "base",
            "amountPerTrade": 1.25,
        })

    def test_x3_has_a_trail_and_no_take_profit(self):
        body, _notes = entry_payload(
            "CODE",
            side=-1,
            size=10,
            entry=100,
            stop=105,
            tp=None,
            atr=2,
            exit_rule="X3",
            execution={"order_type": "market"},
            amount_type="base",
            leverage=3,
        )
        self.assertNotIn("takeProfits", body)
        # Activación cuando el trailing supera el stop inicial: (3-2.5)*ATR/entrada = 0.01.
        # Distancia del trailing: 3*ATR/entrada = 0.06.
        self.assertEqual(body["trailingStop"], {"activation": 0.01, "execute": 0.06})
        self.assertEqual(body["orderType"], "market")
        self.assertNotIn("orderTypeSettings", body)


class RiskAndStateTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 16, 12, 10, tzinfo=timezone.utc)
        self.sig_time = pd.Timestamp(self.now - timedelta(hours=1, minutes=3))
        self.cfg = {
            "capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05,
            "kill_dd_r": -70, "warn_dd_r": -45,
        }

    def _run(self, signals, state=None, **kw):
        state = empty_state() if state is None else state
        frames = {"BTC": {"1h": _bar(self.sig_time, 100.0)}}
        with patch("seg_live.engine.collect_signals", return_value=signals):
            return run_once(
                frames=frames,
                forming=None,
                now=self.now,
                state=state,
                dry_run=kw.get("dry_run", True),
                codes=kw.get("codes"),
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                sender=kw.get("sender"),
                config=kw.get("config", self.cfg),
                wallet=kw.get("wallet"),
                wallet_known=kw.get("wallet_known", False),
                open_coins=kw.get("open_coins"),
            )

    def test_list_sent_and_base_dir_do_not_crash_or_resend(self):
        sig = _signal("BTC", "MAJ_RV2_SHORT", self.sig_time)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state.json").write_text(json.dumps({"sent": []}), encoding="utf-8")
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}):
                first = self._run([sig])
                self.assertEqual(len(first["payloads"]), 1)
                self.assertIsInstance(first["state"]["sent"], dict)
                (Path(tmp) / "state.json").write_text(
                    json.dumps({"sent": [sig["event_id"]], "positions": [], "closed": []}),
                    encoding="utf-8",
                )
                fresh = empty_state()
                second = self._run([sig], state=fresh)
        self.assertEqual(second["payloads"], [])
        self.assertIsInstance(second["state"]["sent"], dict)
        self.assertIn(sig["event_id"], second["state"]["sent"])

    def test_same_strategy_coin_and_bar_is_not_sent_twice(self):
        sig = _signal("BTC", "MAJ_RV2_SHORT", self.sig_time)
        first = self._run([sig])
        first["state"]["bars_done"] = []
        second = self._run([sig], state=first["state"])
        self.assertEqual(len(first["payloads"]), 1)
        self.assertEqual(second["payloads"], [])

    def test_state_is_persisted_when_the_pass_crashes_after_the_post(self):
        state = empty_state()
        saved = {}

        def work():
            state["sent"]["seg_v1:MAJ_RV2_SHORT:BTC:1"] = {"kind": "entry", "dry_run": False}
            raise RuntimeError("despues del POST")

        with self.assertRaises(RuntimeError):
            call_and_persist(work, lambda result: saved.update(sent=dict(state["sent"]), result=result))
        self.assertEqual(saved["sent"]["seg_v1:MAJ_RV2_SHORT:BTC:1"]["kind"], "entry")
        self.assertIsNone(saved["result"])

    def test_merge_keeps_sent_from_both_sides(self):
        local = empty_state()
        local["sent"] = {"a": {"kind": "entry"}}
        remote = {"sent": ["b"], "positions": [{
            "event_id": "p1", "coin": "ETH", "strategy": "MAJ_RV2_SHORT",
        }]}
        merged = merge_live(local, remote)
        self.assertIn("a", merged["sent"])
        self.assertIn("b", merged["sent"])
        self.assertEqual(merged["positions"][0]["event_id"], "p1")

    def test_migration_from_old_state(self):
        old = {"sent": ["seg_v1:x"], "realized_r": -3, "closed": [
            {"event_id": "c1", "pnl_usd": -2.5, "dry_run": False, "r": -1},
        ]}
        state = migrate_state(old)
        self.assertIsInstance(state["sent"], dict)
        self.assertIn("seg_v1:x", state["sent"])
        self.assertAlmostEqual(state["realized_usd"], -2.5)
        self.assertAlmostEqual(state["peak_usd"], -2.5)
        self.assertFalse(state["warn_dd_sent"])

    def test_kill_from_peak_ignores_drawdown_from_inception(self):
        state = empty_state()
        state["realized_usd"] = 30 * 1.05
        state["peak_usd"] = 30 * 1.05
        logs = []
        _book(state, {"event_id": "e", "strategy": "S", "coin": "BTC", "side_name": "short",
                      "risk_usd": 1.05, "dry_run": False},
              {"r": -60, "exit_reason": "sl", "exit_time": self.now}, self.cfg, logs)
        self.assertFalse(state["kill_latched"])
        self.assertGreater(drawdown_r(state, {"risk_usd": 1.05}), -70)

    def test_kill_from_peak_latches_and_still_manages_the_exit(self):
        state = empty_state()
        state["realized_usd"] = 20 * 1.05
        state["peak_usd"] = 20 * 1.05
        _book(state, {"event_id": "e", "strategy": "S", "coin": "ETH", "side_name": "short",
                      "risk_usd": 1.05, "dry_run": False},
              {"r": -70, "exit_reason": "sl", "exit_time": self.now}, self.cfg, [])
        self.assertTrue(state["kill_latched"])
        self.assertEqual(state["kill_reason"], "dd_pico")
        held = {
            "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1",
            "strategy": "MAJ_RV2_SHORT", "segment": "majors", "tf": "1h", "exit_rule": "X2",
            "coin": "BTC", "side": -1, "side_name": "short",
            "signal_time": self.sig_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entry": 100.0, "stop": 110.0, "tp": 80.0, "atr": 5.0, "size": 0.2,
            "risk_usd": 1.05, "dry_run": False, "fill_status": "mercado", "order_type": "market",
        }
        state["positions"] = [held]
        closed = {"open": False, "exit": 100.0, "exit_reason": "tiempo", "exit_time": self.now, "r": -0.2, "stop_actual": 110.0}
        with patch("seg_live.engine.manage_open", return_value=closed):
            result = self._run(
                [_signal("BTC", "MAJ_ICHI1H_SHORT", self.sig_time)],
                state=state, dry_run=False,
                codes={"BTC": {"exit_short": "SALIDA", "enter_short": "ENTRADA"}},
                sender=lambda body, coin=None: None,
            )
        self.assertEqual([p["kind"] for p in result["payloads"]], ["exit"])
        self.assertTrue(result["state"]["kill_latched"])

    def test_peak_updates_only_on_live_closes(self):
        state = empty_state()
        pos = {"event_id": "e", "strategy": "S", "coin": "BTC", "side_name": "short",
               "risk_usd": 1.05, "dry_run": True}
        _book(state, pos, {"r": 5, "exit_reason": "tp", "exit_time": self.now}, self.cfg, [])
        self.assertEqual(state["realized_usd"], 0)
        self.assertEqual(state["peak_usd"], 0)
        pos["dry_run"] = False
        pos["event_id"] = "f"
        _book(state, pos, {"r": 5, "exit_reason": "tp", "exit_time": self.now}, self.cfg, [])
        self.assertAlmostEqual(state["realized_usd"], 5.25)
        self.assertAlmostEqual(state["peak_usd"], 5.25)

    def test_reset_rearms_from_the_current_level(self):
        state = empty_state()
        state["realized_usd"] = -10
        state["peak_usd"] = 50
        state["kill_latched"] = True
        state["warn_dd_sent"] = True
        state["kill_reason"] = "dd_pico"
        apply_kill_reset(state, "nuevo", [])
        self.assertFalse(state["kill_latched"])
        self.assertEqual(state["peak_usd"], -10)
        self.assertFalse(state["warn_dd_sent"])
        self.assertEqual(state["kill_reason"], "")

    def test_warn_once_per_drawdown(self):
        state = empty_state()
        state["peak_usd"] = 100
        state["realized_usd"] = 100 - 45 * 1.05
        logs = []
        ensure_kill(state, {"risk_usd": 1.05, "warn_dd_r": -45, "kill_dd_r": -70}, logs, self.now)
        ensure_kill(state, {"risk_usd": 1.05, "warn_dd_r": -45, "kill_dd_r": -70}, logs, self.now)
        self.assertEqual(sum(1 for line in logs if line.startswith("aviso drawdown")), 1)
        self.assertFalse(state["kill_latched"])

    def test_kill_uses_usd_not_the_sum_of_trade_r(self):
        state = empty_state()
        state["peak_usd"] = 0
        for eid, risk, r in (("a", 2.0, -10), ("b", 0.5, -10)):
            _book(state, {"event_id": eid, "strategy": "S", "coin": "BTC", "side_name": "short",
                          "risk_usd": risk, "dry_run": False},
                  {"r": r, "exit_reason": "sl", "exit_time": self.now}, self.cfg, [])
        dd = drawdown_r(state, {"risk_usd": 1.05})
        self.assertAlmostEqual(state["realized_usd"], -25)
        self.assertAlmostEqual(dd, -25 / 1.05)
        self.assertNotAlmostEqual(dd, -20)

    def test_live_r_includes_the_builder_fee(self):
        paper = r_multiple(-1, 100, 102, 2, 2.0, "majors")
        entry_fee, exit_fee = side_costs("majors", maker_entry=False)
        live = r_multiple(-1, 100, 102, 2, 2.0, "majors", entry_fee=entry_fee, exit_fee=exit_fee)
        self.assertAlmostEqual(paper - live, 0.0007 / 0.04)
        maker_entry, _exit = side_costs("majors", maker_entry=True)
        self.assertAlmostEqual(maker_entry, 0.00015 + 0.00035)

    def test_wallet_blocks_a_second_entry_and_adopts_a_timeout(self):
        sig = _signal("BTC", "MAJ_RV2_SHORT", self.sig_time)
        codes = {"BTC": {"enter_short": "ENTRADA"}}
        held = [{"coin": "BTC", "side_name": "short", "entry_px": 101.0, "size": 0.2}]
        blocked = self._run([sig], dry_run=False, codes=codes, wallet=held, wallet_known=True, sender=lambda body, coin=None: None)
        self.assertEqual(blocked["payloads"], [])
        self.assertTrue(any("ya tiene la moneda" in line for line in blocked["logs"]))

        def boom(body, coin=None):
            raise RuntimeError("TimeoutError")

        first = self._run([sig], dry_run=False, codes=codes, wallet=[], wallet_known=True, sender=boom)
        self.assertEqual(first["state"]["positions"][0]["fill_status"], "incierto")
        self.assertIn(sig["event_id"], first["state"]["sent"])
        second = self._run(
            [sig], state=first["state"], dry_run=False, codes=codes,
            wallet=held, wallet_known=True, sender=boom,
        )
        self.assertEqual(second["payloads"], [])
        self.assertEqual(second["state"]["positions"][0]["fill_status"], "confirmada")
        self.assertAlmostEqual(second["state"]["positions"][0]["fill_entry"], 101.0)

    def test_a_missing_fill_adds_no_r_and_a_held_coin_is_not_released(self):
        pending = {
            "event_id": "seg_v1:MAJ_RV2_SHORT:BTC:1",
            "strategy": "MAJ_RV2_SHORT", "coin": "BTC", "side_name": "short",
            "fill_status": "por_confirmar", "dry_run": False, "risk_usd": 1.05,
            "tf": "1h", "segment": "majors",
        }
        state = empty_state()
        state["positions"] = [pending]
        missed = self._run([], state=state, wallet=[], wallet_known=True)
        self.assertEqual(missed["state"]["positions"], [])
        self.assertEqual(missed["state"]["realized_usd"], 0)
        self.assertTrue(any("no cuenta R" in line for line in missed["logs"]))

        held_pos = dict(pending)
        held_pos["fill_status"] = "confirmada"
        held_pos.update({
            "segment": "majors", "tf": "1h", "exit_rule": "X2", "side": -1,
            "signal_time": self.sig_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "entry": 100.0, "stop": 110.0, "atr": 5.0, "size": 0.2, "order_type": "market",
        })
        state = empty_state()
        state["positions"] = [held_pos]
        closed = {"open": False, "exit": 104.0, "exit_reason": "sl", "exit_time": self.now, "r": -1.0, "stop_actual": 104.0}
        with patch("seg_live.engine.manage_open", return_value=closed):
            kept = self._run(
                [], state=state, wallet=[{"coin": "BTC", "side_name": "short", "entry_px": 100, "size": 0.2}],
                wallet_known=True,
            )
        self.assertEqual(len(kept["state"]["positions"]), 1)
        self.assertEqual(kept["state"]["realized_usd"], 0)
        self.assertTrue(any("no se da por cerrada" in line for line in kept["logs"]))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 14, 15, 10, tzinfo=timezone.utc)
        self.sig_time = pd.Timestamp("2026-12-14 13:00", tz="UTC")
        idx = pd.DatetimeIndex([self.sig_time], tz="UTC")
        self.frame = pd.DataFrame(
            {"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]},
            index=idx,
        )
        self.sig = _signal("BTC", "MAJ_RV2_SHORT", self.sig_time, tf="1h")
        self.sig["exit_rule"] = "X2"
        self.sig["atr"] = 1.0
        self.sig["ksl"] = 2.0
        self.sig["tpx"] = 4.0
        self.close = "2026-12-14T14:00:00Z"

    def _run(self, sigs_at, **kw):
        alerts = kw.pop("alerts", None)
        def fake(frames, close_time, start=None, index=None):
            return list(sigs_at.get(_iso(close_time), []))
        state = kw.pop("state", None)
        if state is None:
            state = empty_state()
            state["bars_done"] = ["2026-12-14T13:00:00Z"]
        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            result = run_once(
                frames={"BTC": {"1h": self.frame}},
                forming=None,
                now=self.now,
                state=state,
                dry_run=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                marks=kw.get("marks", {"BTC": 100.0}),
                alerter=None if alerts is None else alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        return result

    def test_recovers_a_bar_from_one_hour_ago_at_the_market(self):
        result = self._run({self.close: [self.sig]})
        self.assertEqual(len(result["payloads"]), 1)
        self.assertEqual(result["payloads"][0]["kind"], "entry")
        self.assertTrue(result["state"]["positions"][0]["recovered"])
        self.assertAlmostEqual(result["state"]["positions"][0]["send_price"], 100.0)
        self.assertTrue(any("recuperada" in line for line in result["logs"]))

    def test_discards_a_signal_older_than_two_hours(self):
        old = "2026-12-14T12:00:00Z"
        sig = dict(self.sig)
        sig["signal_time"] = pd.Timestamp("2026-12-14 11:00", tz="UTC")
        sig["event_id"] = "seg_v1:MAJ_RV2_SHORT:BTC:old"
        alerts = []
        prior = empty_state()
        prior["bars_done"] = ["2026-12-14T10:00:00Z"]
        result = self._run({old: [sig]}, alerts=alerts, state=prior)
        self.assertEqual(result["payloads"], [])
        missed = [n for n in result["notices"] if n["type"] == "signal_missed"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]["reason"], "retraso")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["source"], "seg_guard")
        self.assertTrue(alerts[0]["dry_run"])
        self.assertTrue(any(item.get("reason") == "retraso" for item in alerts[0].get("signals") or []))

    def test_discards_when_the_stop_is_already_crossed(self):
        alerts = []
        result = self._run({self.close: [self.sig]}, marks={"BTC": 103.0}, alerts=alerts)
        self.assertEqual(result["payloads"], [])
        self.assertTrue(any(n["reason"] == "stop_cruzado" for n in result["notices"]))
        self.assertEqual(len(alerts), 1)
        again = self._run(
            {self.close: [self.sig]}, marks={"BTC": 103.0}, alerts=alerts, state=result["state"],
        )
        self.assertEqual(again["payloads"], [])
        self.assertEqual(len(alerts), 1)

    def test_two_passes_do_not_send_the_recovered_entry_twice(self):
        first = self._run({self.close: [self.sig]})
        second = self._run({self.close: [self.sig]}, state=first["state"])
        self.assertEqual(len(first["payloads"]), 1)
        self.assertEqual(second["payloads"], [])
        self.assertEqual(len(second["state"]["positions"]), 1)

    def test_recovered_rr_keeps_three_quarters_of_the_design(self):
        # X2 diseña 2. A 99 queda la mitad: se descarta. En el precio de diseño, no.
        self.assertEqual(late_block_reason(-1, 100.0, 1.0, "X2", 99.0), "rr")
        self.assertIsNone(late_block_reason(-1, 100.0, 1.0, "X2", 100.0))
        self.assertEqual(late_block_reason(-1, 100.0, 1.0, "X2", 102.0), "stop_cruzado")
        # X1 diseña 1:1. Al precio de la señal el R:R restante es el de diseño y se abre.
        self.assertIsNone(late_block_reason(-1, 100.0, 1.0, "X1", 100.0))
        self.assertEqual(late_block_reason(-1, 100.0, 1.0, "X1", 99.2), "rr")

    def test_first_pass_does_not_alert_hours_before_the_first_done_bar(self):
        """El estado de producción de hoy empieza en 2026-12-16T12:00Z."""
        self.now = datetime(2026, 12, 16, 18, 10, tzinfo=timezone.utc)
        seen = []

        def fake(frames, close_time, start=None, index=None):
            seen.append(_iso(close_time))
            if _iso(close_time) == "2026-12-16T11:00:00Z":
                return [self.sig]
            return []

        state = empty_state()
        state["bars_done"] = ["2026-12-16T12:00:00Z"]
        alerts = []
        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            result = run_once(
                frames={"BTC": {"1h": self.frame}},
                forming=None,
                now=self.now,
                state=state,
                dry_run=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                marks={"BTC": 100.0},
                alerter=alerts.append,
            )
        self.assertTrue(all(hour >= "2026-12-16T12:00:00Z" for hour in seen))
        for note in result["notices"]:
            hour = note.get("hour") or note.get("signal_time") or ""
            self.assertGreaterEqual(hour, "2026-12-16T12:00:00Z")
        self.assertIn("2026-12-16T11:00:00Z", result["state"]["bars_done"])
        for alert in alerts:
            marks = list(alert.get("hours") or [])
            if alert.get("hour"):
                marks.append(alert["hour"])
            if alert.get("signal_time"):
                marks.append(alert["signal_time"])
            self.assertTrue(marks)
            self.assertTrue(all(item >= "2026-12-16T12:00:00Z" for item in marks))

    def test_a_current_bar_older_than_55_minutes_is_late_not_dropped(self):
        # Minuto 2: la vela vigente es la de las 15:00, cerrada hace 62 minutos.
        self.now = datetime(2026, 12, 14, 16, 2, tzinfo=timezone.utc)
        close = "2026-12-14T15:00:00Z"
        sig = dict(self.sig)
        sig["signal_time"] = pd.Timestamp("2026-12-14 14:00", tz="UTC")
        sig["event_id"] = "seg_v1:MAJ_RV2_SHORT:BTC:late-current"
        idx = pd.DatetimeIndex([sig["signal_time"]], tz="UTC")
        self.frame = pd.DataFrame(
            {"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]},
            index=idx,
        )
        result = self._run({close: [sig]})
        self.assertEqual(len(result["payloads"]), 1)
        self.assertTrue(result["state"]["positions"][0]["recovered"])

    def test_a_failed_send_retries_once_alert_and_keeps_the_hour_open(self):
        calls = {"n": 0}
        alerts = []

        def sender(body, coin=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("HTTP 400")

        def run(state):
            def fake(frames, close_time, start=None, index=None):
                return [self.sig] if _iso(close_time) == self.close else []
            with patch("seg_live.engine.signals_on_close", side_effect=fake):
                return run_once(
                    frames={"BTC": {"1h": self.frame}},
                    forming=None,
                    now=self.now,
                    state=state,
                    dry_run=False,
                    codes={"BTC": {"enter_short": "CODIGO"}},
                    sender=sender,
                    sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                    marks={"BTC": 100.0},
                    alerter=alerts.append,
                    wallet=[],
                    wallet_known=True,
                    config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                )

        started = empty_state()
        started["bars_done"] = ["2026-12-14T13:00:00Z"]
        first = run(started)
        self.assertEqual(first["payloads"], [])
        self.assertNotIn(self.close, first["state"]["bars_done"])
        self.assertEqual([a["reason"] for a in alerts], ["envio"])
        second = run(first["state"])
        self.assertEqual(len(second["payloads"]), 1)
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("CODIGO", "\n".join(second["logs"]))

    def test_two_passes_on_the_same_initial_state_send_one_entry(self):
        import copy
        import os
        initial = empty_state()
        initial["bars_done"] = ["2026-12-14T13:00:00Z"]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}):
                def fake(frames, close_time, start=None, index=None):
                    return [self.sig] if _iso(close_time) == self.close else []
                def once(state):
                    with patch("seg_live.engine.signals_on_close", side_effect=fake):
                        return run_once(
                            frames={"BTC": {"1h": self.frame}},
                            forming=None,
                            now=self.now,
                            state=state,
                            dry_run=True,
                            sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                            marks={"BTC": 100.0},
                            config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                        )
                first = once(copy.deepcopy(initial))
                second = once(copy.deepcopy(initial))
        self.assertEqual(len(first["payloads"]), 1)
        self.assertEqual(second["payloads"], [])

    def test_recovered_signal_close_is_the_signal_bar(self):
        later = pd.Timestamp("2026-12-14 14:00", tz="UTC")
        idx = pd.DatetimeIndex([self.sig_time, later], tz="UTC")
        self.frame = pd.DataFrame(
            {"o": [100.0, 100.0], "h": [101.0, 101.0], "l": [99.0, 99.0], "c": [100.0, 130.0], "v": [1.0, 1.0]},
            index=idx,
        )
        result = self._run({self.close: [self.sig]})
        self.assertEqual(len(result["payloads"]), 1)
        self.assertAlmostEqual(result["state"]["positions"][0]["signal_close"], 100.0)

    def test_signal_index_matches_scanning_each_close(self):
        from seg_live.engine import signal_index, signals_on_close
        raw = walk(n=900, seed=4)
        frames = {"BTC": {"1h": raw}}
        index = signal_index(frames)
        closes = list(raw.index[10::15])
        for ts in closes:
            close = ts + pd.Timedelta(hours=1)
            direct = signals_on_close(frames, close)
            cached = signals_on_close(frames, close, index=index)
            self.assertEqual(
                [s["event_id"] for s in direct],
                [s["event_id"] for s in cached],
            )


class ClaimAndFillTests(unittest.TestCase):
    def test_a_stale_claim_can_be_taken_and_a_fresh_one_alerts_once(self):
        from seg_live.engine import claim_entry
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        slot = "MAJ_RV2_SHORT|BTC|2026-12-16T16:00:00Z"
        eid = "seg_v1:MAJ_RV2_SHORT:BTC:1"
        state = empty_state()
        state["claims"][slot] = {
            "run": "otra",
            "event_id": eid,
            "at": "2026-12-16T17:50:00Z",
        }
        self.assertEqual(claim_entry(state, slot, eid, now), "taken")
        state["claims"][slot]["at"] = "2026-12-16T17:40:00Z"
        self.assertEqual(claim_entry(state, slot, eid, now), "ok")
        self.assertNotEqual(state["claims"][slot]["run"], "otra")

    def test_log_only_skips_do_not_alert_and_a_gap_is_one_notice(self):
        now = datetime(2026, 12, 14, 15, 10, tzinfo=timezone.utc)
        sig_a = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-14 11:00", tz="UTC"))
        sig_a["event_id"] = "seg_v1:MAJ_RV2_SHORT:BTC:a"
        sig_b = _signal("ETH", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-14 11:00", tz="UTC"))
        sig_b["event_id"] = "seg_v1:MAJ_RV2_SHORT:ETH:b"
        idx = pd.DatetimeIndex([pd.Timestamp("2026-12-14 11:00", tz="UTC")], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        alerts = []

        def fake(frames, close_time, start=None, index=None):
            if _iso(close_time) == "2026-12-14T12:00:00Z":
                return [sig_a, sig_b]
            return []

        state = empty_state()
        state["bars_done"] = ["2026-12-14T10:00:00Z"]
        live = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-14 13:00", tz="UTC"))
        live["exit_rule"] = "X2"
        live["event_id"] = "seg_v1:MAJ_RV2_SHORT:BTC:pausa"

        def fake_live(frames, close_time, start=None, index=None):
            if _iso(close_time) == "2026-12-14T14:00:00Z":
                return [live]
            return []

        held = empty_state()
        held["bars_done"] = ["2026-12-14T13:00:00Z"]
        with patch("seg_live.engine.signals_on_close", side_effect=fake_live):
            paused = run_once(
                frames={"BTC": {"1h": frame}, "ETH": {"1h": frame}},
                forming=None, now=now, state=held, dry_run=True, paused=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}, "ETH": {"szDecimals": 5, "maxLeverage": 40}},
                alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertEqual(alerts, [])
        self.assertTrue(any("pausa" in line for line in paused["logs"]))
        alerts.clear()
        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            missed = run_once(
                frames={"BTC": {"1h": frame}, "ETH": {"1h": frame}},
                forming=None, now=now, state=state, dry_run=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}, "ETH": {"szDecimals": 5, "maxLeverage": 40}},
                alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        grouped = [a for a in alerts if a.get("type") == "hour_gap" and a.get("count")]
        self.assertEqual(len(grouped), 1)
        self.assertGreaterEqual(grouped[0]["count"], 2)
        self.assertGreaterEqual(len(grouped[0]["signals"]), 2)

    def test_prune_drops_claims_older_than_48_hours(self):
        from seg_live.engine import _prune
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        state = empty_state()
        state["claims"] = {
            "viejo": {"run": "a", "event_id": "e", "at": "2026-12-14T10:00:00Z"},
            "nuevo": {"run": "b", "event_id": "f", "at": "2026-12-16T17:00:00Z"},
        }
        _prune(state, now)
        self.assertNotIn("viejo", state["claims"])
        self.assertIn("nuevo", state["claims"])

    def test_recovered_post_only_uses_the_send_for_the_fill(self):
        from seg_live.engine import classify_fills, maker_limit, maker_start
        pos = {
            "event_id": "seg_v1:MID_ICHI_SHORT:AVAX:1",
            "strategy": "MID_ICHI_SHORT",
            "coin": "AVAX",
            "side": -1,
            "side_name": "short",
            "fill_status": "pendiente",
            "order_type": "best_bid_ask_limit",
            "after_max_attempts": "cancel",
            "chase": 0.0025,
            "signal_close": 100.0,
            "entry": 100.0,
            "entry_time": "2026-12-14T14:00:00Z",
            "send_price": 90.0,
            "send_time": "2026-12-14T15:10:00Z",
            "recovered": True,
        }
        self.assertEqual(maker_start(pos), "2026-12-14T15:10:00Z")
        self.assertEqual(maker_limit(pos), 90.0)
        state = empty_state()
        state["positions"] = [pos]
        # El máximo 95 toca 90 y no llega a 100: solo llena si el límite es el envío.
        classify_fills(state, {"seg_v1:MID_ICHI_SHORT:AVAX:1": [(90.0, 95.0, 89.0, 94.0)]}, [], datetime(2026, 12, 14, 15, 20, tzinfo=timezone.utc))
        self.assertEqual(state["positions"][0]["fill_status"], "fill")
        self.assertAlmostEqual(state["positions"][0]["fill_price"], 90.0)

    def test_four_hour_entry_uses_the_next_1h_open_and_its_wick(self):
        from seg_live.engine import _paper_already_closed, _planned_entry
        sig_time = pd.Timestamp("2026-12-14 08:00", tz="UTC")
        sig = _signal("AVAX", "MID_ICHI_SHORT", sig_time, tf="4h")
        sig["exit_rule"] = "X1"
        sig["atr"] = 1.0
        h1_idx = pd.DatetimeIndex([
            pd.Timestamp("2026-12-14 08:00", tz="UTC"),
            pd.Timestamp("2026-12-14 12:00", tz="UTC"),
        ], tz="UTC")
        h1 = pd.DataFrame(
            {"o": [100.0, 110.0], "h": [101.0, 113.0], "l": [99.0, 109.0], "c": [100.0, 111.0], "v": [1.0, 1.0]},
            index=h1_idx,
        )
        h4_idx = pd.DatetimeIndex([pd.Timestamp("2026-12-14 08:00", tz="UTC")], tz="UTC")
        h4 = pd.DataFrame({"o": [100.0], "h": [101.0], "l": [99.0], "c": [100.0], "v": [1.0]}, index=h4_idx)
        frames = {"AVAX": {"1h": h1, "4h": h4}}
        planned = _planned_entry(sig, frames)
        self.assertAlmostEqual(planned, 110.0)
        self.assertTrue(_paper_already_closed(sig, frames, planned))

    def test_a_send_that_never_lands_is_not_an_hour_gap(self):
        now = datetime(2026, 12, 14, 18, 10, tzinfo=timezone.utc)
        sig = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-14 13:00", tz="UTC"))
        sig["exit_rule"] = "X2"
        sig["event_id"] = "seg_v1:MAJ_RV2_SHORT:BTC:tarde"
        idx = pd.DatetimeIndex([sig["signal_time"]], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        alerts = []
        state = empty_state()
        state["bars_done"] = ["2026-12-14T12:00:00Z"]
        state["notices"]["envio:" + sig["event_id"]] = {"at": "2026-12-14T15:00:00Z", "type": "signal_skipped", "reason": "envio"}

        def fake(frames, close_time, start=None, index=None):
            if _iso(close_time) == "2026-12-14T14:00:00Z":
                return [sig]
            return []

        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            result = run_once(
                frames={"BTC": {"1h": frame}}, forming=None, now=now, state=state, dry_run=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertFalse(any(n.get("type") == "hour_gap" and n.get("hour") == "2026-12-14T14:00:00Z" for n in result["notices"]))
        missed = [n for n in result["notices"] if n.get("type") == "signal_missed" and n.get("reason") == "envio"]
        self.assertEqual(len(missed), 1)


class ActionsClaimTests(unittest.TestCase):
    def _repo(self, path):
        import shutil
        import subprocess
        bare = path / "origin.git"
        seed = path / "seed"
        work = path / "work"
        subprocess.run(["git", "init", "--bare", "-b", "detector-state", str(bare)], check=True, cwd=path)
        subprocess.run(["git", "init", "-b", "detector-state", str(seed)], check=True, cwd=path)
        (seed / "seg_live").mkdir()
        (seed / "seg_live" / "state.json").write_text('{"version": 1}\n', encoding="utf-8")
        subprocess.run(["git", "add", "-A"], check=True, cwd=seed)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "commit", "-m", "estado"], check=True, cwd=seed, env=env)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], check=True, cwd=seed)
        subprocess.run(["git", "push", "origin", "detector-state"], check=True, cwd=seed)
        subprocess.run(["git", "clone", str(bare), str(work)], check=True, cwd=path)
        scripts = work / "scripts"
        scripts.mkdir(exist_ok=True)
        pkg = work / "seg_live"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        root = Path(__file__).resolve().parent
        shutil.copy(root / "scripts" / "seg_live_save_state.sh", scripts / "seg_live_save_state.sh")
        shutil.copy(root / "seg_live" / "state_io.py", pkg / "state_io.py")
        subprocess.run(
            ["git", "fetch", "--no-tags", "--depth=1", "origin",
             "+refs/heads/detector-state:refs/remotes/origin/detector-state"],
            check=True, cwd=work,
        )
        return work

    def _pass(self, work, base, run_id, now, sig, close, frame, anchor="2026-12-14T13:00:00Z"):
        alerts = []

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == close else []

        state = empty_state()
        state["bars_done"] = [anchor]
        with patch.dict(os.environ, {
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": run_id,
            "SEG_LIVE_BASE": str(base),
            "SEG_LIVE_ROOT": str(work),
        }):
            with patch("seg_live.engine.signals_on_close", side_effect=fake):
                result = run_once(
                    frames={"BTC": {"1h": frame}},
                    forming=None,
                    now=now,
                    state=state,
                    dry_run=True,
                    sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                    marks={"BTC": 100.0},
                    alerter=alerts.append,
                    config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                )
        return result, alerts

    def _clock(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        if now.minute < 10:
            now = now.replace(minute=10)
        close = (now.replace(minute=0, second=0) - timedelta(hours=1))
        sig_time = close - timedelta(hours=1)
        anchor = (close - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return now, close.strftime("%Y-%m-%dT%H:%M:%SZ"), sig_time, anchor

    def _push_state_as_is(self, work, text):
        """Sube el JSON tal cual, sin el merge que devolvería la reserva fresca."""
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        blob_path = work / "caduca-state.json"
        blob_path.write_text(text, encoding="utf-8")
        blob = subprocess.check_output(
            ["git", "hash-object", "-w", str(blob_path)], cwd=work, text=True,
        ).strip()
        parent = subprocess.check_output(
            ["git", "rev-parse", "refs/remotes/origin/detector-state"], cwd=work, text=True,
        ).strip()
        index = work / "caduca.index"
        env["GIT_INDEX_FILE"] = str(index)
        subprocess.run(["git", "read-tree", parent], cwd=work, env=env, check=True)
        subprocess.run(
            ["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},seg_live/state.json"],
            cwd=work, env=env, check=True,
        )
        tree = subprocess.check_output(["git", "write-tree"], cwd=work, env=env, text=True).strip()
        commit = subprocess.check_output(
            ["git", "commit-tree", tree, "-p", parent, "-m", "caduca"],
            cwd=work, env=env, text=True,
        ).strip()
        subprocess.run(
            ["git", "push", "origin", f"{commit}:refs/heads/detector-state"],
            cwd=work, env=env, check=True,
        )
        index.unlink(missing_ok=True)
        blob_path.unlink(missing_ok=True)

    def test_actions_claim_sends_once_across_two_clones(self):
        now, close, sig_time, anchor = self._clock()
        sig = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp(sig_time))
        sig["exit_rule"] = "X2"
        idx = pd.DatetimeIndex([pd.Timestamp(sig_time)], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "b").mkdir()
            work_a = self._repo(root / "a")
            work_b = self._repo(root / "b")
            # Los dos clones empujan al mismo remoto.
            subprocess_env_remote = (root / "a" / "origin.git")
            subprocess.run(
                ["git", "remote", "set-url", "origin", str(subprocess_env_remote)],
                check=True, cwd=work_b,
            )
            first, _alerts = self._pass(work_a, work_a / "base", "run-a", now, sig, close, frame, anchor)
            second, _alerts_b = self._pass(work_b, work_b / "base", "run-b", now, sig, close, frame, anchor)
        self.assertEqual(len(first["payloads"]), 1)
        self.assertEqual(second["payloads"], [])
        self.assertTrue(any("reservada" in line for line in second["logs"]))
        self.assertFalse(any(a.get("reason") == "reservada" for a in _alerts_b))

    def test_an_expired_claim_is_taken_after_the_ttl(self):
        from seg_live.engine import claim_entry, slot_key
        now, close, sig_time, anchor = self._clock()
        sig = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp(sig_time))
        sig["exit_rule"] = "X2"
        idx = pd.DatetimeIndex([pd.Timestamp(sig_time)], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        with tempfile.TemporaryDirectory() as tmp:
            work = self._repo(Path(tmp))
            base = work / "base"
            env = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_RUN_ID": "run-muerta",
                "SEG_LIVE_BASE": str(base),
                "SEG_LIVE_ROOT": str(work),
            }
            state = empty_state()
            with patch.dict(os.environ, env):
                self.assertEqual(claim_entry(state, slot, sig["event_id"], now), "ok")
            early, early_alerts = self._pass(
                work, base, "run-siguiente", now, sig, close, frame, anchor,
            )
            disk = json.loads((base / "state.json").read_text(encoding="utf-8"))
            # La caducidad se mide con el reloj real del merge, no con el `now` simulado.
            disk["claims"][slot]["at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=20)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            raw = json.dumps(disk) + "\n"
            (base / "state.json").write_text(raw, encoding="utf-8")
            self._push_state_as_is(work, raw)
            late, _late_alerts = self._pass(
                work, base, "run-viva", now, sig, close, frame, anchor,
            )
        self.assertEqual(early["payloads"], [])
        self.assertFalse(any(a.get("reason") == "reservada" for a in early_alerts))
        self.assertEqual(len(late["payloads"]), 1)

    def test_a_posted_claim_is_not_sent_twice(self):
        """111 reserva y muere; 223 postea y muere; 224 no reenvía."""
        from seg_live.engine import claim_entry, slot_key
        now, close, sig_time, anchor = self._clock()
        sig = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp(sig_time))
        sig["exit_rule"] = "X2"
        idx = pd.DatetimeIndex([pd.Timestamp(sig_time)], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        with tempfile.TemporaryDirectory() as tmp:
            work = self._repo(Path(tmp))
            base = work / "base"
            with patch.dict(os.environ, {
                "GITHUB_ACTIONS": "true",
                "GITHUB_RUN_ID": "111",
                "SEG_LIVE_BASE": str(base),
                "SEG_LIVE_ROOT": str(work),
            }):
                self.assertEqual(claim_entry(empty_state(), slot, sig["event_id"], now), "ok")
            disk = json.loads((base / "state.json").read_text(encoding="utf-8"))
            self.assertNotIn("posted", disk["claims"][slot])
            disk["claims"][slot]["at"] = (
                datetime.now(timezone.utc) - timedelta(minutes=20)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            raw = json.dumps(disk) + "\n"
            (base / "state.json").write_text(raw, encoding="utf-8")
            self._push_state_as_is(work, raw)
            posted, alerts_223 = self._pass(work, base, "223", now, sig, close, frame, anchor)
            saved = json.loads((base / "state.json").read_text(encoding="utf-8"))
            self.assertIn("posted", saved["claims"][slot])
            self.assertNotIn(sig["event_id"], saved.get("sent") or {})
            again, alerts_224 = self._pass(work, base, "224", now, sig, close, frame, anchor)
        self.assertEqual(len(posted["payloads"]), 1)
        self.assertEqual(again["payloads"], [])
        self.assertEqual(sum(1 for a in alerts_224 if a.get("reason") == "incierto"), 1)
        self.assertEqual(again["state"]["positions"][0]["fill_status"], "incierto")
        self.assertFalse(any(a.get("reason") == "incierto" for a in alerts_223))

    def test_a_failed_claim_push_does_not_close_the_hour(self):
        now = datetime(2026, 12, 14, 15, 10, tzinfo=timezone.utc)
        sig = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-14 13:00", tz="UTC"))
        sig["exit_rule"] = "X2"
        idx = pd.DatetimeIndex([sig["signal_time"]], tz="UTC")
        frame = pd.DataFrame({"o": [100.0], "h": [100.0], "l": [100.0], "c": [100.0], "v": [1.0]}, index=idx)
        alerts = []

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == "2026-12-14T14:00:00Z" else []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "seg_live").mkdir()
            (root / "seg_live" / "__init__.py").write_text("", encoding="utf-8")
            src = Path(__file__).resolve().parent
            (root / "scripts" / "seg_live_save_state.sh").write_text(
                "#!/bin/sh\nexit 1\n", encoding="utf-8",
            )
            state = empty_state()
            state["bars_done"] = ["2026-12-14T13:00:00Z"]
            with patch.dict(os.environ, {
                "GITHUB_ACTIONS": "true",
                "GITHUB_RUN_ID": "run-fail",
                "SEG_LIVE_BASE": str(root / "base"),
                "SEG_LIVE_ROOT": str(root),
            }):
                with patch("seg_live.engine.signals_on_close", side_effect=fake):
                    first = run_once(
                        frames={"BTC": {"1h": frame}}, forming=None, now=now, state=state,
                        dry_run=True, sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                        marks={"BTC": 100.0}, alerter=alerts.append,
                        config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                    )
                    second = run_once(
                        frames={"BTC": {"1h": frame}}, forming=None, now=now, state=first["state"],
                        dry_run=True, sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                        marks={"BTC": 100.0}, alerter=alerts.append,
                        config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                    )
        self.assertEqual(first["payloads"], [])
        self.assertNotIn("2026-12-14T14:00:00Z", first["state"]["bars_done"])
        self.assertEqual(sum(1 for a in alerts if a.get("reason") == "envio"), 1)
        self.assertEqual(second["payloads"], [])


class MarketAndFetchTests(unittest.TestCase):
    def test_midcap_keeps_the_1h_open_and_a_wick_inside_the_4h_bar(self):
        from seg_live.engine import _paper_already_closed, _planned_entry
        from seg_live.run import build_market, needed_tfs
        self.assertIn("1h", needed_tfs()["midcaps"])
        idx = pd.date_range("2026-09-01", periods=1600, freq="h", tz="UTC")
        df = pd.DataFrame({
            "o": np.full(1600, 100.0),
            "h": np.full(1600, 101.0),
            "l": np.full(1600, 99.0),
            "c": np.full(1600, 100.0),
            "v": np.full(1600, 1.0),
        }, index=idx)
        closes = idx[idx.hour == 12]
        target = closes[-3]
        df.loc[target, "o"] = 110.0
        df.loc[target + pd.Timedelta(hours=1), "h"] = 130.0
        now = idx[-1] + pd.Timedelta(hours=1, minutes=5)
        with patch("seg_live.hl.candles", return_value=df), \
                patch("seg_live.hl.funding_rows", return_value=[]):
            frames, _forming, errors, failed = build_market(now.to_pydatetime())
        self.assertNotIn("AVAX", failed)
        self.assertIn("1h", frames["AVAX"])
        self.assertIn("4h", frames["AVAX"])
        sig = _signal("AVAX", "MID_ICHI_SHORT", target - pd.Timedelta(hours=4), tf="4h")
        sig["atr"] = 1.0
        sig["exit_rule"] = "X1"
        planned = _planned_entry(sig, frames)
        self.assertAlmostEqual(planned, 110.0)
        self.assertNotAlmostEqual(planned, 100.0)
        self.assertTrue(_paper_already_closed(sig, frames, planned))
        self.assertTrue(errors == [] or "AVAX" not in "".join(errors))

    def test_expired_remote_claim_loses_to_a_newer_local_one(self):
        from seg_live.state_io import pick_claim
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        remote = {"run": "muerta", "event_id": "e1", "at": "2026-12-16T17:30:00Z"}
        local = {"run": "viva", "event_id": "e1", "at": "2026-12-16T17:55:00Z"}
        self.assertEqual(pick_claim(remote, local, {}, now)["run"], "viva")
        fresh = {"run": "muerta", "event_id": "e1", "at": "2026-12-16T17:50:00Z"}
        self.assertEqual(pick_claim(fresh, local, {}, now)["run"], "muerta")
        self.assertEqual(pick_claim(remote, local, {"e1": {}}, now)["run"], "muerta")
        posted = {"run": "muerta", "event_id": "e1", "at": "2026-12-16T17:30:00Z", "posted": "2026-12-16T17:31:00Z"}
        self.assertEqual(pick_claim(posted, local, {}, now)["run"], "muerta")
        marked = dict(local)
        marked["posted"] = "2026-12-16T17:56:00Z"
        self.assertEqual(pick_claim(remote, marked, {}, now).get("posted"), marked["posted"])

    def test_fetch_failure_does_not_return_the_old_tip(self):
        src = (Path(__file__).resolve().parent / "scripts" / "seg_live_save_state.sh").read_text(encoding="utf-8")
        start = src.index("fetch_tip()")
        end = src.index("\n}", start)
        func = src[start:end + 2]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            subprocess.run(["git", "init", "-b", "detector-state", str(repo)], check=True)
            (repo / "seg_live").mkdir()
            (repo / "seg_live" / "state.json").write_text("{}\n", encoding="utf-8")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "add", "-A"], check=True, cwd=repo)
            subprocess.run(["git", "commit", "-m", "tip"], check=True, cwd=repo, env=env)
            subprocess.run(["git", "update-ref", "refs/remotes/origin/detector-state", "HEAD"], check=True, cwd=repo)
            subprocess.run(["git", "remote", "add", "origin", str(Path(tmp) / "no-existe.git")], check=True, cwd=repo)
            script = func + """
if parent=$(fetch_tip); then
  echo "TIP $parent"
  exit 3
fi
echo OK
"""
            result = subprocess.run(["bash", "-c", script], cwd=repo, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("OK", result.stdout)
        self.assertNotIn("TIP ", result.stdout)


class PaceAndWalletTests(unittest.TestCase):
    def test_every_info_call_has_its_documented_weight(self):
        from seg_live.pace import info_weight
        self.assertEqual(info_weight("clearinghouseState"), 2)
        self.assertEqual(info_weight("meta"), 20)
        self.assertEqual(info_weight("metaAndAssetCtxs"), 20)
        self.assertEqual(info_weight("candleSnapshot", 0), 20)
        self.assertEqual(info_weight("candleSnapshot", 60), 21)
        self.assertEqual(info_weight("candleSnapshot", 3000), 70)
        self.assertEqual(info_weight("fundingHistory", 20), 21)
        self.assertEqual(info_weight("fundingHistory", 500), 45)

    def test_candle_pass_fits_inside_the_engine_timeout(self):
        from seg_live.pace import (
            CANDLE_BUDGET, GUARD_WEIGHT_PER_MINUTE, WEIGHT_PER_MINUTE,
            candle_page_weights, info_weight, pass_elapsed, retry_delay,
        )
        from seg_live.spec import START, WARMUP_HOURS, all_coins
        self.assertEqual(CANDLE_BUDGET, 840)
        now = pd.Timestamp("2026-12-16 19:06", tz="UTC")
        start_ms = int((START - pd.Timedelta(hours=WARMUP_HOURS)).timestamp() * 1000)
        end_ms = int(now.timestamp() * 1000) + 3_600_000
        coins = all_coins()
        self.assertEqual(len(coins), 30)
        candle_pages = candle_page_weights(start_ms, end_ms)
        fund_from = START - pd.Timedelta(days=45)
        fund_hours = int((now - fund_from) / pd.Timedelta(hours=1))
        fund_pages = []
        left = fund_hours
        while left > 0:
            n = min(500, left)
            fund_pages.append(info_weight("fundingHistory", n))
            left -= n
        midcaps = 14
        head = [
            info_weight("clearinghouseState"),
            info_weight("metaAndAssetCtxs"),
            info_weight("meta"),
        ]
        full = head + candle_pages * len(coins) + fund_pages * midcaps
        # Sin la página vacía de más (30 × 20). Dos velas de solape y el funding nuevo.
        normal = head + [info_weight("candleSnapshot", 2)] * len(coins)
        normal += [info_weight("fundingHistory", 8)] * midcaps
        request_s = 0.3

        def timed(weights, retries=0):
            elapsed, pace = pass_elapsed(weights, limit=CANDLE_BUDGET)
            for t, _w in pace.grants:
                used = sum(w for ts, w in pace.grants if 0 <= t - ts < 60)
                self.assertLessEqual(used, CANDLE_BUDGET)
                self.assertLessEqual(used + GUARD_WEIGHT_PER_MINUTE, WEIGHT_PER_MINUTE)
            return elapsed + len(weights) * request_s + retries * len(weights) * retry_delay(0), elapsed

        normal_s, normal_wait = timed(normal)
        first_s, first_wait = timed(full)
        self.times = {
            "normal_s": round(normal_s, 1),
            "normal_wait_s": round(normal_wait, 1),
            "first_s": round(first_s, 1),
            "first_wait_s": round(first_wait, 1),
            "normal_weight": sum(normal),
            "first_weight": sum(full),
            "guard_per_min": GUARD_WEIGHT_PER_MINUTE,
        }
        self.assertEqual(sum(normal), 966)
        self.assertLess(normal_s, 120)
        self.assertLess(first_s, 600)

    def test_429_retries_with_retry_after_and_hides_the_body(self):
        import io
        import urllib.error
        from seg_live import hl
        from seg_live.pace import InfoError, PACE
        PACE.events.clear()

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        calls = {"n": 0}

        def fake(req, timeout=30):
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.HTTPError(
                    "https://api.hyperliquid.xyz/info",
                    429,
                    "Too Many",
                    {"Retry-After": "7"},
                    io.BytesIO(b"cuerpo-secreto-no-loguear"),
                )
            return Resp(b'{"ok": 1}')

        slept = []
        body = {
            "type": "candleSnapshot",
            "req": {"coin": "BTC", "interval": "1h", "startTime": 0, "endTime": 3_600_000},
        }
        with patch("seg_live.hl.time.sleep", lambda s: slept.append(s)), \
                patch("urllib.request.urlopen", fake):
            out = hl.post(body, attempts=4)
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(slept, [7, 7])

        def always(req, timeout=30):
            raise urllib.error.HTTPError(
                "https://api.hyperliquid.xyz/info",
                429,
                "Too Many",
                {"Retry-After": "3"},
                io.BytesIO(b"cuerpo-secreto-no-loguear 0xWALLET"),
            )

        with patch("seg_live.hl.time.sleep", lambda s: None), \
                patch("urllib.request.urlopen", always):
            with self.assertRaises(InfoError) as ctx:
                hl.post({"type": "clearinghouseState", "user": "0xWALLET"}, attempts=2)
        self.assertEqual(str(ctx.exception), "HTTP 429 clearinghouseState")
        self.assertNotIn("cuerpo-secreto", str(ctx.exception))
        self.assertNotIn("0xWALLET", str(ctx.exception))
        self.assertNotIn("http", str(ctx.exception))

    def test_wallet_is_read_before_candles_and_retried(self):
        import io
        from contextlib import redirect_stdout
        from seg_guard.levels import DEFAULT_WALLET
        from seg_live.pace import InfoError
        from seg_live.run import load_wallet, prepare_pass
        calls = {"n": 0}

        def boom(addr):
            calls["n"] += 1
            if calls["n"] < 3:
                raise InfoError(429, "clearinghouseState", retry_after=9)
            return [{"coin": "BTC"}], {"BTC": 1.0}

        slept = []
        with patch("seg_live.run.read_account", boom):
            pos, _marks = load_wallet(sleep=slept.append)
        self.assertEqual(slept, [9.0, 9.0])
        self.assertEqual(pos[0]["coin"], "BTC")

        order = []

        def lw():
            order.append("wallet")
            return [], {}

        def bm(now, skip=None):
            order.append("velas")
            return {}, {}, [], []

        def mw(state, now):
            order.append("minutos")
            return {}

        state = empty_state()
        state["positions"] = [{"fill_status": "pendiente", "event_id": "e", "coin": "BTC"}]
        now = datetime(2026, 12, 16, 14, 6, tzinfo=timezone.utc)
        with patch("seg_live.run.load_wallet", lw), \
                patch("seg_live.run.build_market", bm), \
                patch("seg_live.run.minute_windows", mw):
            prepare_pass(now, state)
        self.assertEqual(order, ["wallet", "velas", "minutos"])

        def down(addr):
            raise InfoError(500, "clearinghouseState")

        buf = io.StringIO()
        slept.clear()
        with patch("seg_live.run.read_account", down), redirect_stdout(buf):
            pos, marks = load_wallet(sleep=slept.append)
        self.assertIsNone(pos)
        self.assertEqual(marks, {})
        self.assertEqual(slept, [2.0, 5.0, 10.0])
        text = buf.getvalue()
        self.assertIn("HTTP 500 clearinghouseState", text)
        self.assertNotIn(DEFAULT_WALLET, text)
        self.assertNotIn("http", text)

    def test_guard_logs_the_http_code_and_endpoint(self):
        import io
        from contextlib import redirect_stdout
        from seg_guard.watch import cycle
        from seg_live.pace import InfoError

        def reader():
            raise InfoError(429, "clearinghouseState")

        buf = io.StringIO()
        with patch("seg_guard.watch.step", return_value=[]), \
                patch("seg_guard.watch.handle"), \
                redirect_stdout(buf):
            cycle(
                datetime(2026, 12, 16, 14, 6, tzinfo=timezone.utc),
                {},
                dry_run=True,
                codes={},
                wallet_reader=reader,
                pilot={},
            )
        text = buf.getvalue()
        self.assertIn("HTTP 429 clearinghouseState", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("0x", text)

    def test_unread_wallet_does_not_close_the_signal(self):
        now = datetime(2026, 12, 16, 12, 10, tzinfo=timezone.utc)
        sig_time = pd.Timestamp(now - timedelta(hours=1, minutes=3))
        sig = _signal("BTC", "MAJ_RV2_SHORT", sig_time)
        frame = _bar(sig_time, 100.0)
        codes = {"BTC": {"enter_short": "ENTRADA"}}
        alerts = []
        hour = "2026-12-16T12:00:00Z"

        def once(wallet, state):
            with patch("seg_live.engine.collect_signals", return_value=[sig]):
                return run_once(
                    frames={"BTC": {"1h": frame}},
                    forming=None,
                    now=now,
                    state=state,
                    dry_run=False,
                    codes=codes,
                    sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                    sender=lambda body, coin=None: None,
                    config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                    wallet=wallet,
                    wallet_known=True,
                    marks={"BTC": 100.0},
                    alerter=alerts.append,
                )

        first = once(None, empty_state())
        self.assertEqual(first["payloads"], [])
        self.assertNotIn(hour, first["state"]["bars_done"])
        self.assertEqual(sum(1 for a in alerts if a.get("reason") == "sin_wallet"), 1)
        second = once(None, first["state"])
        self.assertEqual(second["payloads"], [])
        self.assertNotIn(hour, second["state"]["bars_done"])
        self.assertEqual(sum(1 for a in alerts if a.get("reason") == "sin_wallet"), 1)
        third = once([], second["state"])
        self.assertEqual(len(third["payloads"]), 1)
        self.assertIn(hour, third["state"]["bars_done"])

    def test_wallet_failure_past_two_hours_is_one_missed_alert(self):
        now = datetime(2026, 12, 16, 15, 10, tzinfo=timezone.utc)
        sig = _signal("BTC", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-16 11:00", tz="UTC"))
        state = empty_state()
        state["bars_done"] = ["2026-12-16T11:00:00Z", "2026-12-16T13:00:00Z"]
        state["notices"] = {
            f"sin_wallet:{sig['event_id']}": {
                "at": "2026-12-16T12:10:00Z", "type": "signal_skipped", "reason": "sin_wallet",
            },
        }
        alerts = []

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == "2026-12-16T12:00:00Z" else []

        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            result = run_once(
                frames={"BTC": {"1h": _bar(sig["signal_time"])}},
                forming=None,
                now=now,
                state=state,
                dry_run=True,
                alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        missed = [a for a in alerts if a.get("type") == "signal_missed" and a.get("reason") == "sin_wallet"]
        self.assertEqual(len(missed), 1)
        self.assertFalse(any(a.get("type") == "hour_gap" for a in alerts))
        self.assertIn("2026-12-16T12:00:00Z", result["state"]["bars_done"])


class CacheAndSendTests(unittest.TestCase):
    def test_incremental_cache_matches_the_regression_entries(self):
        from seg_live.book import simulate
        from seg_live.market_cache import merge_rows
        raw = walk()
        rows = []
        for ts, row in raw.iterrows():
            rows.append([
                int(pd.Timestamp(ts).timestamp() * 1000),
                float(row.o), float(row.h), float(row.l), float(row.c), float(row.v),
            ])
        merged = merge_rows(rows[:-5], rows[-7:], 6)
        self.assertEqual([r[0] for r in merged], [r[0] for r in rows])
        for old, new in zip(rows, merged):
            self.assertEqual(old, new)

        def as_raw(series_rows):
            idx = pd.to_datetime([r[0] for r in series_rows], unit="ms", utc=True)
            df = pd.DataFrame(
                {"o": [r[1] for r in series_rows], "h": [r[2] for r in series_rows],
                 "l": [r[3] for r in series_rows], "c": [r[4] for r in series_rows],
                 "v": [r[5] for r in series_rows]},
                index=idx,
            )
            df["qv"] = df.v * df.c
            df["fr"] = raw["fr"].to_numpy()
            return df

        full = as_raw(rows)
        cached = as_raw(merged)
        checked = []
        for spec in PILOT:
            sid, seg, tf, regla, side, filt, ex = spec
            a = frame_for(spec, full)
            b = frame_for(spec, cached)
            self.assertTrue(a[["o", "h", "l", "c"]].equals(b[["o", "h", "l", "c"]]))
            trades = simulate(sid, seg, tf, regla, side, filt, ex, "BTC", a, start=a.index[0])
            other = simulate(sid, seg, tf, regla, side, filt, ex, "BTC", b, start=b.index[0])
            self.assertEqual(len(trades), len(other))
            for left, right in zip(trades, other):
                if left["open"]:
                    continue
                self.assertEqual(left["signal_time"], right["signal_time"])
                self.assertAlmostEqual(left["entry"], right["entry"], places=8)
                self.assertAlmostEqual(left["stop"], right["stop"], places=8)
                self.assertAlmostEqual(left["exit"], right["exit"], places=8)
                self.assertAlmostEqual(left["r"], right["r"], places=6)
                checked.append(sid)
        self.assertGreaterEqual(len(checked), 18)

    def test_second_pass_requests_only_the_new_tail(self):
        from seg_live.run import build_market
        idx = pd.date_range("2026-09-01", periods=1600, freq="h", tz="UTC")
        df = pd.DataFrame({
            "o": np.full(1600, 100.0), "h": np.full(1600, 101.0),
            "l": np.full(1600, 99.0), "c": np.linspace(100.0, 116.0, 1600),
            "v": np.full(1600, 1.0),
        }, index=idx)
        df.iloc[-1, df.columns.get_loc("c")] = 130.0
        calls = []

        def candles(coin, interval, start_ms, end_ms, now_ms=None):
            calls.append(int(start_ms))
            return df

        now = (idx[-1] + pd.Timedelta(hours=1, minutes=5)).to_pydatetime()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}), \
                    patch("seg_live.hl.candles", side_effect=candles), \
                    patch("seg_live.hl.funding_rows", return_value=[]):
                first, _, errors, failed = build_market(now)
                self.assertEqual(failed, [])
                calls.clear()
                second, _, errors2, failed2 = build_market(now)
        self.assertFalse(errors)
        self.assertFalse(errors2)
        self.assertEqual(failed2, [])
        self.assertGreater(len(calls), 0)
        last_ms = int(idx[-1].timestamp() * 1000)
        self.assertTrue(all(start >= last_ms - 3 * 3_600_000 for start in calls))
        self.assertAlmostEqual(float(first["AVAX"]["1h"].c.iloc[-1]), float(second["AVAX"]["1h"].c.iloc[-1]))
        self.assertAlmostEqual(float(second["AVAX"]["1h"].c.iloc[-1]), 130.0)

    def test_send_time_is_the_post_clock(self):
        now = datetime(2026, 12, 16, 12, 10, tzinfo=timezone.utc)
        wall = datetime(2026, 12, 16, 12, 10, 42, tzinfo=timezone.utc)
        sig_time = pd.Timestamp(now - timedelta(hours=1, minutes=3))
        sig = _signal("BTC", "MAJ_RV2_SHORT", sig_time)
        with patch("seg_live.engine.collect_signals", return_value=[sig]), \
                patch("seg_live.engine._wall_now", return_value=wall):
            result = run_once(
                frames={"BTC": {"1h": _bar(sig_time, 100.0)}},
                forming=None,
                now=now,
                state=empty_state(),
                dry_run=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertEqual(result["state"]["positions"][0]["send_time"], "2026-12-16T12:10:42Z")

    def test_a_failed_coin_is_recovered_then_missed_once(self):
        now = datetime(2026, 12, 16, 15, 10, tzinfo=timezone.utc)
        sig_time = pd.Timestamp("2026-12-16 13:00", tz="UTC")
        sig = _signal("BTC", "MAJ_RV2_SHORT", sig_time)
        sig["exit_rule"] = "X2"
        close = "2026-12-16T14:00:00Z"
        frame = _bar(sig_time, 100.0)
        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z"]

        def fake(frames, close_time, start=None, index=None):
            if "BTC" not in (frames or {}):
                return []
            return [sig] if _iso(close_time) == close else []

        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            first = run_once(
                frames={}, forming=None, now=now, state=state, dry_run=True,
                failed_coins=["BTC"],
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertEqual(first["payloads"], [])
        self.assertIn(close, first["state"]["bars_done"])
        self.assertIn("BTC", first["state"]["coin_gaps"][close]["open"])
        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            second = run_once(
                frames={"BTC": {"1h": frame}}, forming=None, now=now,
                state=first["state"], dry_run=True,
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                marks={"BTC": 100.0},
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertEqual(len(second["payloads"]), 1)
        self.assertNotIn("BTC", second["state"]["coin_gaps"][close]["open"])
        self.assertIn("BTC", second["state"]["coin_gaps"][close]["done"])

        late = datetime(2026, 12, 16, 17, 30, tzinfo=timezone.utc)
        missed_state = empty_state()
        missed_state["bars_done"] = ["2026-12-16T13:00:00Z", close]
        missed_state["coin_gaps"] = {close: ["BTC"]}
        alerts = []
        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            lost = run_once(
                frames={}, forming=None, now=late, state=missed_state, dry_run=True,
                failed_coins=["BTC"], alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
            run_once(
                frames={}, forming=None, now=late, state=lost["state"], dry_run=True,
                failed_coins=["BTC"], alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        missed = [a for a in alerts if a.get("reason") == "sin_velas"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(lost["state"]["coin_gaps"][close]["open"], [])
        self.assertIn("BTC", lost["state"]["coin_gaps"][close]["done"])

    def test_a_posted_live_claim_relays_at_most_once(self):
        from seg_live.engine import slot_key
        now = datetime(2026, 12, 16, 15, 10, tzinfo=timezone.utc)
        sig_time = pd.Timestamp("2026-12-16 13:00", tz="UTC")
        sig = _signal("BTC", "MAJ_RV2_SHORT", sig_time)
        sig["exit_rule"] = "X2"
        close = "2026-12-16T14:00:00Z"
        frame = _bar(sig_time, 100.0)
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z"]
        claim = {
            "run": "223", "event_id": sig["event_id"],
            "at": "2026-12-16T14:40:00Z", "posted": "2026-12-16T14:41:00Z",
        }
        state["claims"][slot] = dict(claim)
        codes = {"BTC": {"enter_short": "ENTRADA"}}

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == close else []

        def once(state, wallet, known=True):
            with patch("seg_live.engine.signals_on_close", side_effect=fake):
                return run_once(
                    frames={"BTC": {"1h": frame}}, forming=None, now=now, state=state,
                    dry_run=False, codes=codes,
                    sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                    sender=lambda body, coin=None: None,
                    wallet=wallet, wallet_known=known, marks={"BTC": 100.0},
                    config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                )

        blind = once(state, None)
        self.assertEqual(blind["payloads"], [])
        self.assertNotIn(close, blind["state"]["bars_done"])
        flat = once(state, [])
        self.assertEqual(len(flat["payloads"]), 1)
        self.assertTrue(flat["state"]["claims"][slot].get("relay"))
        again = once(flat["state"], [])
        self.assertEqual(again["payloads"], [])
        held_state = empty_state()
        held_state["bars_done"] = ["2026-12-16T13:00:00Z"]
        held_state["claims"][slot] = dict(claim)
        held = once(held_state, [{"coin": "BTC", "side_name": "short", "entry_px": 100, "size": 1}])
        self.assertEqual(held["payloads"], [])
        self.assertEqual(held["state"]["positions"][0]["fill_status"], "confirmada")

    def test_meta_and_funding_take_weight_before_the_call(self):
        import io
        from seg_live import hl
        from seg_live.pace import PACE
        PACE.events.clear()

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake(req, timeout=30):
            return Resp(b'{"universe":[]}')

        before = len(PACE.grants)
        with patch("urllib.request.urlopen", fake):
            hl.post({"type": "meta"})
            hl.post({
                "type": "fundingHistory", "coin": "BTC",
                "startTime": 0, "endTime": 20 * 3_600_000,
            })
        gained = [w for _t, w in PACE.grants[before:]]
        self.assertIn(20, gained)
        self.assertIn(21, gained)


class ReviewPassTests(unittest.TestCase):
    def test_candles_stop_when_the_current_hour_is_in(self):
        from seg_live import hl
        from seg_live.pace import PACE
        PACE.events.clear()
        floor = int(datetime(2026, 12, 16, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)
        now_ms = floor + 7 * 60 * 1000
        calls = []

        def fake(body, attempts=6):
            calls.append(int(body["req"]["startTime"]))
            t = floor
            return [{"t": t, "T": t + 3_600_000, "o": "1", "h": "1", "l": "1", "c": "1", "v": "1"}]

        with patch("seg_live.hl.post", side_effect=fake):
            hl.candles("BTC", "1h", floor - 2 * 3_600_000, now_ms + 3_600_000, now_ms=now_ms)
        self.assertEqual(len(calls), 1)

    def test_empty_btc_is_a_gap_and_the_open_candle_is_not_cached(self):
        from seg_live.market_cache import drop_open_rows, has_close_at_floor, read_cache
        from seg_live.run import build_market
        idx = pd.date_range("2026-09-01", periods=1600, freq="h", tz="UTC")
        df = pd.DataFrame({
            "o": np.full(1600, 100.0), "h": np.full(1600, 101.0),
            "l": np.full(1600, 99.0), "c": np.full(1600, 100.0), "v": np.full(1600, 1.0),
        }, index=idx)
        now = (idx[-1] + pd.Timedelta(hours=1, minutes=5)).to_pydatetime()
        now_ms = int(pd.Timestamp(now).timestamp() * 1000)
        forming = [[int(idx[-1].timestamp() * 1000) + 3_600_000, 1, 1, 1, 1, 1]]
        self.assertEqual(drop_open_rows(forming, now_ms), [])
        self.assertFalse(has_close_at_floor(forming, now_ms))

        def candles(coin, interval, start_ms, end_ms, now_ms=None):
            if coin == "BTC":
                return None
            return df

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}), \
                    patch("seg_live.hl.candles", side_effect=candles), \
                    patch("seg_live.hl.funding_rows", return_value=[]):
                _frames, _forming, _errors, failed = build_market(now)
            self.assertIn("BTC", failed)
            cached = read_cache(Path(tmp) / "market.json")
            for _coin, slot in (cached or {}).get("coins", {}).items():
                for row in slot.get("1h") or []:
                    self.assertLessEqual(int(row[0]) + 3_600_000, now_ms)

    def test_full_funding_starts_forty_five_days_before_the_paper(self):
        from seg_live.run import build_market
        from seg_live.spec import START
        idx = pd.date_range("2026-09-01", periods=1600, freq="h", tz="UTC")
        df = pd.DataFrame({
            "o": np.full(1600, 100.0), "h": np.full(1600, 101.0),
            "l": np.full(1600, 99.0), "c": np.full(1600, 100.0), "v": np.full(1600, 1.0),
        }, index=idx)
        now = (idx[-1] + pd.Timedelta(hours=1, minutes=5)).to_pydatetime()
        starts = []

        def rows(coin, start_ms, end_ms):
            starts.append(int(start_ms))
            return [
                [int(end_ms) - 2 * 3_600_000, 0.0001],
                [int(end_ms) - 3_600_000, 0.0001],
            ]

        expected = int((START - pd.Timedelta(days=45)).timestamp() * 1000)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}), \
                    patch("seg_live.hl.candles", return_value=df), \
                    patch("seg_live.hl.funding_rows", side_effect=rows):
                build_market(now)
                self.assertTrue(starts)
                self.assertTrue(all(item == expected for item in starts))
                starts.clear()
                build_market(now)
        self.assertTrue(starts)
        self.assertTrue(all(item > expected for item in starts))

    def test_http_400_does_not_burn_the_retry(self):
        now = datetime(2026, 12, 16, 15, 10, tzinfo=timezone.utc)
        sig_time = pd.Timestamp("2026-12-16 13:00", tz="UTC")
        sig = _signal("BTC", "MAJ_RV2_SHORT", sig_time)
        sig["exit_rule"] = "X2"
        close = "2026-12-16T14:00:00Z"
        frame = _bar(sig_time, 100.0)
        from seg_live.engine import slot_key
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z"]
        calls = {"n": 0}

        def sender(body, coin=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("HTTP 400")

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == close else []

        def once(state, send):
            with patch("seg_live.engine.signals_on_close", side_effect=fake):
                return run_once(
                    frames={"BTC": {"1h": frame}}, forming=None, now=now, state=state,
                    dry_run=False, codes={"BTC": {"enter_short": "ENTRADA"}},
                    sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                    sender=send, marks={"BTC": 100.0}, wallet=[], wallet_known=True,
                    config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                )

        first = once(state, sender)
        claim = first["state"]["claims"][slot]
        self.assertNotIn("posted", claim)
        self.assertTrue(claim.get("failed"))
        self.assertEqual(first["payloads"], [])
        self.assertNotIn(close, first["state"]["bars_done"])
        second = once(first["state"], lambda body, coin=None: None)
        self.assertEqual(len(second["payloads"]), 1)

    def test_posted_post_only_is_uncertain_and_not_relayed(self):
        from seg_live.engine import slot_key
        now = datetime(2026, 12, 16, 15, 10, tzinfo=timezone.utc)
        sig_time = pd.Timestamp("2026-12-16 13:00", tz="UTC")
        sig = _signal("BTC", "MID_ICHI_SHORT", sig_time)
        sig["exit_rule"] = "X1"
        close = "2026-12-16T14:00:00Z"
        frame = _bar(sig_time, 100.0)
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z"]
        state["claims"][slot] = {
            "run": "223", "event_id": sig["event_id"],
            "at": "2026-12-16T14:40:00Z", "posted": "2026-12-16T14:41:00Z",
        }
        alerts = []
        sent = []

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == close else []

        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            result = run_once(
                frames={"BTC": {"1h": frame}}, forming=None, now=now, state=state,
                dry_run=False, codes={"BTC": {"enter_short": "ENTRADA"}},
                sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                sender=lambda body, coin=None: sent.append(body),
                wallet=[], wallet_known=True, marks={"BTC": 100.0},
                alerter=alerts.append,
                config={
                    "capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05,
                    "execution": {"MID_ICHI_SHORT": {
                        "order_type": "best_bid_ask_limit", "after_max_attempts": "cancel",
                    }},
                },
            )
        self.assertEqual(sent, [])
        self.assertEqual(result["payloads"], [])
        self.assertEqual(result["state"]["positions"][0]["fill_status"], "incierto")
        self.assertEqual(sum(1 for a in alerts if a.get("reason") == "incierto"), 1)
        self.assertNotIn("relay", result["state"]["claims"][slot])

    def test_a_resolved_coin_is_not_reopened_or_alerted_later(self):
        from seg_live.state_io import _merge_coin_gaps
        hour = "2026-12-16T16:00:00Z"
        sig_time = pd.Timestamp("2026-12-16 15:00", tz="UTC")
        sig = _signal("TIA", "MAJ_RV2_SHORT", sig_time)
        sig["exit_rule"] = "X2"
        link = _bar(sig_time, 100.0)
        tia = _bar(sig_time, 100.0)
        state = empty_state()
        state["bars_done"] = ["2026-12-16T15:00:00Z"]

        def collect(frames, now, start=None):
            if frames and "TIA" in frames:
                return [sig]
            return []

        with patch("seg_live.engine.collect_signals", side_effect=collect):
            first = run_once(
                frames={"LINK": {"1h": link}}, forming=None,
                now=datetime(2026, 12, 16, 16, 7, tzinfo=timezone.utc),
                state=state, dry_run=True, failed_coins=["TIA"],
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        gap = first["state"]["coin_gaps"][hour]
        self.assertIn("TIA", gap["open"])
        self.assertIn("LINK", gap["done"])
        self.assertNotIn("LINK", gap["open"])
        with patch("seg_live.engine.collect_signals", side_effect=collect):
            second = run_once(
                frames={"LINK": {"1h": link}, "TIA": {"1h": tia}}, forming=None,
                now=datetime(2026, 12, 16, 16, 42, tzinfo=timezone.utc),
                state=first["state"], dry_run=True,
                sz={"TIA": {"szDecimals": 2, "maxLeverage": 10}},
                marks={"TIA": 100.0},
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertEqual(len(second["payloads"]), 1)
        self.assertIn("TIA", second["state"]["coin_gaps"][hour]["done"])
        self.assertNotIn("TIA", second["state"]["coin_gaps"][hour]["open"])
        remote = {hour: {"open": ["TIA", "LINK"], "done": [], "gen": "2026-12-16T16:07:00Z"}}
        merged = _merge_coin_gaps(remote, second["state"]["coin_gaps"], datetime(2026, 12, 16, 18, 7, tzinfo=timezone.utc))
        self.assertNotIn("TIA", merged[hour]["open"])
        self.assertNotIn("LINK", merged[hour]["open"])
        late = empty_state()
        late["bars_done"] = list(second["state"]["bars_done"])
        late["coin_gaps"] = merged
        late["sent"] = second["state"]["sent"]
        alerts = []
        with patch("seg_live.engine.collect_signals", return_value=[]):
            run_once(
                frames={"LINK": {"1h": link}}, forming=None,
                now=datetime(2026, 12, 16, 18, 7, tzinfo=timezone.utc),
                state=late, dry_run=True, failed_coins=["SOL"],
                alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        self.assertFalse(any(
            a.get("reason") == "sin_velas" and a.get("hour") == hour for a in alerts
        ))

    def test_market_cache_stays_off_detector_state_and_jobs_do_not_share_it(self):
        from seg_live.market_cache import plan_start, read_cache, write_cache, CANDLE_WIDTH, MAX_CANDLE_HOLE_MS
        root = Path(__file__).resolve().parent
        save = (root / "scripts" / "seg_live_save_state.sh").read_text(encoding="utf-8")
        restore = (root / "scripts" / "seg_live_restore_state.sh").read_text(encoding="utf-8")
        self.assertNotIn("merge_market_file", save)
        self.assertNotIn("add_one market.json", save)
        self.assertIn("git rm --cached --ignore-unmatch seg_live/market.json", save)
        self.assertNotIn("market.json", restore)
        for name in ("seg_live.yml", "seg_guard.yml"):
            text = (root / ".github" / "workflows" / name).read_text(encoding="utf-8")
            self.assertIn("actions/cache/restore@v4", text)
            self.assertIn("actions/cache/save@v4", text)
            self.assertIn("seg-market-${{ github.run_id }}", text)
            self.assertIn("seg-market-", text)
            self.assertNotIn("echo ", text)
        start, incremental = plan_start(
            None, 1_000, width=CANDLE_WIDTH, max_hole_ms=MAX_CANDLE_HOLE_MS, overlap_ms=7_200_000,
        )
        self.assertFalse(incremental)
        self.assertEqual(start, 1_000)
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "job-a" / "market.json"
            b = Path(tmp) / "job-b" / "market.json"
            write_cache(a, {"version": 1, "coins": {"BTC": {"1h": [[1, 1, 1, 1, 1, 1], [3_600_001, 1, 1, 1, 1, 1]]}}})
            write_cache(b, {"version": 1, "coins": {"ETH": {"1h": [[1, 2, 2, 2, 2, 2], [3_600_001, 2, 2, 2, 2, 2]]}}})
            self.assertIn("BTC", read_cache(a)["coins"])
            self.assertNotIn("BTC", read_cache(b)["coins"])
            self.assertIn("ETH", read_cache(b)["coins"])


class RealPathReviewTests(unittest.TestCase):
    def _series(self):
        """Midcaps en su hora real y majors corridos para que RV2 cierre a la vez."""
        from seg_live.spec import SEGMENTS
        raw = walk(n=4500)
        target = pd.Timestamp("2026-12-05 12:00", tz="UTC")
        maj = raw.copy()
        maj.index = maj.index + (target - pd.Timestamp("2026-11-18 04:00", tz="UTC"))
        out = {}
        for seg, coins in SEGMENTS.items():
            base = maj if seg == "majors" else raw
            closed = base.loc[base.index < target]
            prev = float(closed.c.iloc[-1])
            forming_open = prev * 1.002
            bar = pd.DataFrame(
                {"o": [forming_open], "h": [forming_open], "l": [forming_open], "c": [forming_open], "v": [1.0]},
                index=[target],
            )
            packed = pd.concat([closed, bar])
            for coin in coins:
                out[coin] = packed
        now = datetime(2026, 12, 5, 12, 7, tzinfo=timezone.utc)
        return out, now

    def _match_hour(self, raw, target):
        from seg_live.engine import _reference_entry, collect_signals
        from seg_live.book import frame, levels_from_entry
        from seg_live.hl import split_closed
        from seg_live.run import build_market
        from seg_live.spec import SEGMENTS
        books = {}
        for _seg, coins in SEGMENTS.items():
            closed = raw.loc[raw.index < target]
            prev = float(closed.c.iloc[-1])
            forming_open = prev * 1.002
            bar = pd.DataFrame(
                {"o": [forming_open], "h": [forming_open], "l": [forming_open], "c": [forming_open], "v": [1.0]},
                index=[target],
            )
            packed = pd.concat([closed, bar])
            for coin in coins:
                books[coin] = packed
        now = (target + pd.Timedelta(minutes=7)).to_pydatetime()

        def candles(coin, interval, start_ms, end_ms, now_ms=None):
            return books[coin]

        def funding(coin, start_ms, end_ms):
            return [[int(end_ms) - 2 * 3_600_000, 0.0001], [int(end_ms) - 3_600_000, 0.0001]]

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}), \
                    patch("seg_live.hl.candles", side_effect=candles), \
                    patch("seg_live.hl.funding_rows", side_effect=funding):
                frames, forming, errors, failed = build_market(now)
        self.assertFalse(failed, errors)
        self.assertTrue(forming)
        ref = {}
        ref_open = {}
        for coin, full in books.items():
            closed, open_px = split_closed(full, pd.Timestamp(now), "1h")
            ref_open[coin] = open_px
            ref[coin] = {tf: frame(closed, tf, None) for tf in frames[coin]}
        live = collect_signals(frames, now)
        main_sigs = collect_signals(ref, now)
        self.assertEqual(
            sorted((s["strategy"], s["coin"]) for s in live),
            sorted((s["strategy"], s["coin"]) for s in main_sigs),
        )
        for sig in live:
            entry, used_close = _reference_entry(sig, frames[sig["coin"]][sig["tf"]], forming.get(sig["coin"]))
            main_entry, main_used = _reference_entry(
                sig, ref[sig["coin"]][sig["tf"]], ref_open[sig["coin"]],
            )
            lv = levels_from_entry(sig["side"], entry, sig["atr"], sig["exit_rule"])
            main_lv = levels_from_entry(sig["side"], main_entry, sig["atr"], sig["exit_rule"])
            self.assertAlmostEqual(entry, main_entry)
            self.assertAlmostEqual(lv["stop"], main_lv["stop"])
            self.assertEqual(lv["tp"] is None, main_lv["tp"] is None)
            if lv["tp"] is not None:
                self.assertAlmostEqual(lv["tp"], main_lv["tp"])
            self.assertFalse(used_close)
            self.assertFalse(main_used)
            self.assertAlmostEqual(entry, forming[sig["coin"]][1])
        return len(live)

    def test_on_time_entries_use_the_forming_open_like_main(self):
        raw = walk(n=4500)
        total = 0
        for target in (
            pd.Timestamp("2026-12-05 12:00", tz="UTC"),
            pd.Timestamp("2026-11-18 04:00", tz="UTC"),
        ):
            total += self._match_hour(raw, target)
        self.assertGreaterEqual(total, 18)

    def test_a_cut_pass_does_not_redownload_saved_coins(self):
        from seg_live.run import build_market
        books, now = self._series()
        calls = []

        def candles(coin, interval, start_ms, end_ms, now_ms=None):
            calls.append((coin, int(start_ms)))
            done = {c for c, _s in calls}
            if len(done) > 6:
                raise SystemExit("corte")
            return books[coin]

        def funding(coin, start_ms, end_ms):
            return [[int(end_ms) - 2 * 3_600_000, 0.0001], [int(end_ms) - 3_600_000, 0.0001]]

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"SEG_LIVE_BASE": tmp}), \
                    patch("seg_live.hl.funding_rows", side_effect=funding):
                with patch("seg_live.hl.candles", side_effect=candles):
                    with self.assertRaises(SystemExit):
                        build_market(now)
                from seg_live.market_cache import read_cache
                saved = list(read_cache(Path(tmp) / "market.json")["coins"])
                self.assertGreaterEqual(len(saved), 6)
                calls.clear()

                def candles2(coin, interval, start_ms, end_ms, now_ms=None):
                    calls.append((coin, int(start_ms)))
                    return books[coin]

                with patch("seg_live.hl.candles", side_effect=candles2):
                    _frames, forming, errors, failed = build_market(now)
        self.assertTrue(forming)
        self.assertFalse(failed, errors)
        full_start = min(s for _c, s in calls)
        for coin in saved:
            starts = [s for c, s in calls if c == coin]
            self.assertTrue(starts, coin)
            self.assertGreater(min(starts), full_start, coin)

    def test_j5_third_attempt_sends_after_two_real_merges(self):
        host = ActionsClaimTests()
        now = datetime(2026, 12, 16, 15, 10, tzinfo=timezone.utc)
        sig_time = pd.Timestamp("2026-12-16 13:00", tz="UTC")
        sig = _signal("BTC", "MAJ_RV2_SHORT", sig_time)
        sig["exit_rule"] = "X2"
        close = "2026-12-16T14:00:00Z"
        frame = _bar(sig_time, 100.0)
        from seg_live.engine import slot_key
        slot = slot_key(sig["strategy"], sig["coin"], sig["signal_time"])
        calls = {"n": 0}

        def sender(body, coin=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise RuntimeError("HTTP 400")

        def fake(frames, close_time, start=None, index=None):
            return [sig] if _iso(close_time) == close else []

        with tempfile.TemporaryDirectory() as tmp:
            work = host._repo(Path(tmp))
            base = work / "base"
            state = empty_state()
            state["bars_done"] = ["2026-12-16T13:00:00Z"]
            payloads = []
            for run_id in ("400-a", "400-b", "400-c"):
                with patch.dict(os.environ, {
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_RUN_ID": run_id,
                    "SEG_LIVE_BASE": str(base),
                    "SEG_LIVE_ROOT": str(work),
                }):
                    with patch("seg_live.engine.signals_on_close", side_effect=fake):
                        result = run_once(
                            frames={"BTC": {"1h": frame}}, forming={"BTC": (pd.Timestamp(sig_time) + pd.Timedelta(hours=1), 100.2)},
                            now=now, state=state, dry_run=False,
                            codes={"BTC": {"enter_short": "ENTRADA"}},
                            sz={"BTC": {"szDecimals": 5, "maxLeverage": 40}},
                            sender=sender, wallet=[], wallet_known=True, marks={"BTC": 100.0},
                            config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
                        )
                disk = json.loads((base / "state.json").read_text(encoding="utf-8"))
                state = result["state"]
                payloads.append(result["payloads"])
                if run_id != "400-c":
                    claim = disk["claims"][slot]
                    self.assertNotIn("posted", claim)
                    self.assertTrue(claim.get("failed"))
                    self.assertNotIn("relay", claim)
        self.assertEqual(payloads[0], [])
        self.assertEqual(payloads[1], [])
        self.assertEqual(len(payloads[2]), 1)

    def test_s5_s6_s7_keep_the_gap_until_the_signal_is_named(self):
        from seg_live.state_io import GAP_KEEP, _merge_coin_gaps
        self.assertGreaterEqual(GAP_KEEP, timedelta(hours=6))
        self.assertGreaterEqual(GAP_KEEP, timedelta(hours=48))
        hour = "2026-12-16T16:00:00Z"
        # s6: un hueco abierto de más de 48 h se poda en el merge.
        late = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        kept = _merge_coin_gaps(
            {}, {hour: {"open": ["TIA"], "done": [], "gen": "2026-12-16T16:07:00Z"}}, late,
        )
        self.assertNotIn(hour, kept)
        dropped = _merge_coin_gaps(
            {}, {hour: {"open": [], "done": ["TIA"], "gen": "2026-12-16T16:42:00Z"}}, late,
        )
        self.assertNotIn(hour, dropped)
        # s5: falta una pasada y pasan más de 2 h 30; el hueco sigue y avisa.
        now = datetime(2026, 12, 16, 19, 10, tzinfo=timezone.utc)
        merged = _merge_coin_gaps(
            {}, {hour: {"open": ["TIA"], "done": [], "gen": "2026-12-16T16:07:00Z"}}, now,
        )
        self.assertIn("TIA", merged[hour]["open"])
        state = empty_state()
        state["bars_done"] = ["2026-12-16T15:00:00Z", hour]
        state["coin_gaps"] = merged
        alerts = []
        missed = run_once(
            frames={}, forming=None, now=now, state=state, dry_run=True,
            failed_coins=["TIA"], alerter=alerts.append,
            config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
        )
        self.assertTrue(any(a.get("reason") == "sin_velas" and a.get("hour") == hour for a in alerts))
        # s7: TIA vuelve pasadas las 2 h. La señal de las 16:00 se nombra.
        sig = _signal("TIA", "MAJ_RV2_SHORT", pd.Timestamp("2026-12-16 15:00", tz="UTC"))
        back = empty_state()
        back["bars_done"] = ["2026-12-16T15:00:00Z", hour]
        back["coin_gaps"] = {
            hour: {"open": ["TIA"], "done": [], "gen": "2026-12-16T17:55:00Z", "pending_alert": True},
        }
        alerts = []

        def fake(frames, close_time, start=None, index=None):
            if "TIA" in (frames or {}) and _iso(close_time) == hour:
                return [sig]
            return []

        with patch("seg_live.engine.signals_on_close", side_effect=fake):
            named = run_once(
                frames={"TIA": {"1h": _bar(sig["signal_time"], 100.0)}},
                forming=None,
                now=datetime(2026, 12, 16, 18, 7, tzinfo=timezone.utc),
                state=back, dry_run=True, alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        missed_rows = [
            n for n in named["notices"]
            if n.get("type") == "signal_missed" and n.get("reason") == "retraso" and n.get("coin") == "TIA"
        ]
        self.assertEqual(len(missed_rows), 1)
        self.assertEqual(named["payloads"], [])


class LowSeverityTests(unittest.TestCase):
    def test_pending_alert_clears_when_the_gap_closes(self):
        hour = "2026-12-16T16:00:00Z"
        sig_time = pd.Timestamp("2026-12-16 15:00", tz="UTC")
        state = empty_state()
        state["bars_done"] = ["2026-12-16T15:00:00Z", hour]
        state["coin_gaps"] = {
            hour: {"open": ["TIA"], "done": [], "gen": "2026-12-16T16:07:00Z", "pending_alert": True},
        }
        with patch("seg_live.engine.signals_on_close", return_value=[]):
            result = run_once(
                frames={"TIA": {"1h": _bar(sig_time, 100.0)}},
                forming=None,
                now=datetime(2026, 12, 16, 16, 42, tzinfo=timezone.utc),
                state=state,
                dry_run=True,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )
        rec = result["state"]["coin_gaps"][hour]
        self.assertEqual(rec["open"], [])
        self.assertIn("TIA", rec["done"])
        self.assertFalse(rec["pending_alert"])

    def test_open_gap_older_than_48h_is_alerted_and_pruned(self):
        now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        hour = "2026-12-16T16:00:00Z"
        state = empty_state()
        state["bars_done"] = ["2026-12-16T15:00:00Z"]
        state["coin_gaps"] = {
            hour: {"open": ["TIA"], "done": [], "gen": "2026-12-16T16:07:00Z", "pending_alert": True},
        }
        alerts = []
        result = run_once(
            frames={}, forming=None, now=now, state=state, dry_run=True,
            alerter=alerts.append,
            config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
        )
        self.assertTrue(any(
            a.get("type") == "signal_missed" and a.get("reason") == "sin_velas" and a.get("hour") == hour
            for a in alerts
        ))
        self.assertNotIn(hour, result["state"]["coin_gaps"])
        self.assertTrue(any("hueco viejo" in line and "TIA" in line for line in result["logs"]))

    def test_sin_velas_is_grouped_and_not_repeated_within_a_day(self):
        close = "2026-12-16T14:00:00Z"
        later = "2026-12-16T15:00:00Z"

        def once(now, state, alerts):
            return run_once(
                frames={}, forming=None, now=now, state=state, dry_run=True,
                failed_coins=["BTC", "ETH"], alerter=alerts.append,
                config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
            )

        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z", close]
        state["coin_gaps"] = {close: ["BTC", "ETH"]}
        alerts = []
        first = once(datetime(2026, 12, 16, 17, 30, tzinfo=timezone.utc), state, alerts)
        sin = [a for a in alerts if a.get("reason") == "sin_velas"]
        self.assertEqual(len(sin), 1)
        self.assertCountEqual(sin[0].get("coins") or [], ["BTC", "ETH"])
        alerts.clear()
        second = once(datetime(2026, 12, 16, 18, 30, tzinfo=timezone.utc), first["state"], alerts)
        second["state"]["bars_done"] = list(second["state"]["bars_done"]) + [later]
        second["state"]["coin_gaps"][later] = {
            "open": ["BTC", "ETH"], "done": [], "gen": later, "pending_alert": True,
        }
        alerts.clear()
        third = once(datetime(2026, 12, 16, 20, 30, tzinfo=timezone.utc), second["state"], alerts)
        self.assertEqual([a for a in alerts if a.get("reason") == "sin_velas"], [])
        book = dict(third["state"]["coin_fail_notice"])
        book["BTC"] = "2026-12-15T00:00:00Z"
        third["state"]["coin_fail_notice"] = book
        fresh = "2026-12-17T16:00:00Z"
        third["state"]["bars_done"] = list(third["state"]["bars_done"]) + [fresh]
        third["state"]["coin_gaps"][fresh] = {
            "open": ["BTC"], "done": [], "gen": fresh, "pending_alert": True,
        }
        alerts.clear()
        warned = once(datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc), third["state"], alerts)
        again = [a for a in alerts if a.get("reason") == "sin_velas"]
        self.assertEqual(len(again), 1)
        self.assertIn("BTC", again[0].get("coins") or [])
        healed = run_once(
            frames={"BTC": {"1h": _bar(pd.Timestamp("2026-12-17 19:00", tz="UTC"), 100.0)}},
            forming=None,
            now=datetime(2026, 12, 17, 20, 10, tzinfo=timezone.utc),
            state=warned["state"],
            dry_run=True,
            config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
        )
        self.assertNotIn("BTC", healed["state"].get("coin_fail_notice") or {})
        self.assertTrue(any("recuperadas" in line for line in healed["logs"]))
        relapse = "2026-12-17T19:00:00Z"
        healed["state"]["bars_done"] = list(healed["state"]["bars_done"]) + [relapse]
        healed["state"]["coin_gaps"][relapse] = {
            "open": ["BTC"], "done": [], "gen": relapse, "pending_alert": True,
        }
        alerts.clear()
        once(datetime(2026, 12, 17, 22, 30, tzinfo=timezone.utc), healed["state"], alerts)
        self.assertEqual(len([a for a in alerts if a.get("reason") == "sin_velas"]), 1)

    def test_recovery_beats_an_older_remote_notice(self):
        """El aviso remoto de las 18:07 no vuelve después de la recuperación de las 19:07."""
        cfg = {"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05}
        hour = "2026-12-16T16:00:00Z"
        state = empty_state()
        state["bars_done"] = ["2026-12-16T15:00:00Z", hour, "2026-12-16T17:00:00Z"]
        state["coin_gaps"] = {
            hour: {"open": ["TIA"], "done": [], "gen": hour, "pending_alert": True},
        }
        alerts = []
        failed = run_once(
            frames={}, forming=None,
            now=datetime(2026, 12, 16, 18, 7, tzinfo=timezone.utc),
            state=state, dry_run=True, failed_coins=["TIA"],
            alerter=alerts.append, config=cfg,
        )
        self.assertEqual(failed["state"]["coin_fail_notice"].get("TIA"), "2026-12-16T18:07:00Z")
        remote = json.loads(json.dumps(failed["state"]))
        remote["coin_fail_notice"]["ETH"] = "2026-12-16T18:30:00Z"
        healed = run_once(
            frames={"TIA": {"1h": _bar(pd.Timestamp("2026-12-16 18:00", tz="UTC"), 100.0)}},
            forming=None,
            now=datetime(2026, 12, 16, 19, 7, tzinfo=timezone.utc),
            state=failed["state"], dry_run=True, config=cfg,
        )
        self.assertNotIn("TIA", healed["state"]["coin_fail_notice"])
        self.assertEqual(healed["state"]["coin_fail_recovered"].get("TIA"), "2026-12-16T19:07:00Z")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "detector-state", str(repo)], check=True)
            (repo / "seg_live").mkdir()
            (repo / "seg_live" / "state.json").write_text(
                json.dumps(remote) + "\n", encoding="utf-8",
            )
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "aviso"], cwd=repo, check=True, env=env)
            parent = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
            ).stdout.strip()
            local_path = Path(tmp) / "state.json"
            local_path.write_text(json.dumps(healed["state"]) + "\n", encoding="utf-8")
            previous = os.getcwd()
            os.chdir(repo)
            try:
                merged = merge_state_file(local_path, parent, "seg_live/state.json")
            finally:
                os.chdir(previous)
        self.assertNotIn("TIA", merged["coin_fail_notice"])
        self.assertEqual(merged["coin_fail_recovered"].get("TIA"), "2026-12-16T19:07:00Z")
        self.assertEqual(merged["coin_fail_notice"].get("ETH"), "2026-12-16T18:30:00Z")
        memory = json.loads(json.dumps(merged))
        merge_into(memory, remote)
        self.assertNotIn("TIA", memory["coin_fail_notice"])
        self.assertEqual(memory["coin_fail_recovered"].get("TIA"), "2026-12-16T19:07:00Z")
        self.assertEqual(memory["coin_fail_notice"].get("ETH"), "2026-12-16T18:30:00Z")
        relapse = "2026-12-16T20:00:00Z"
        memory["bars_done"] = list(memory["bars_done"]) + [relapse]
        memory["coin_gaps"][relapse] = {
            "open": ["TIA"], "done": [], "gen": relapse, "pending_alert": True,
        }
        alerts.clear()
        with tempfile.TemporaryDirectory() as base:
            (Path(base) / "state.json").write_text(json.dumps(remote) + "\n", encoding="utf-8")
            with patch.dict(os.environ, {"SEG_LIVE_BASE": base}):
                again = run_once(
                    frames={}, forming=None,
                    now=datetime(2026, 12, 16, 22, 7, tzinfo=timezone.utc),
                    state=memory, dry_run=True, failed_coins=["TIA"],
                    alerter=alerts.append, config=cfg,
                )
        sin = [a for a in alerts if a.get("reason") == "sin_velas" and "TIA" in (a.get("coins") or [])]
        self.assertEqual(len(sin), 1)
        self.assertEqual(again["state"]["coin_fail_notice"].get("TIA"), "2026-12-16T22:07:00Z")
        self.assertNotIn("TIA", again["state"]["coin_fail_recovered"])

    def test_stale_gap_does_not_mark_a_healthy_coin(self):
        now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        hour = "2026-12-16T16:00:00Z"
        state = empty_state()
        state["bars_done"] = ["2026-12-16T15:00:00Z"]
        state["coin_gaps"] = {
            hour: {"open": ["TIA", "BTC"], "done": [], "gen": hour, "pending_alert": True},
        }
        alerts = []
        result = run_once(
            frames={"TIA": {"1h": _bar(pd.Timestamp("2026-12-16 15:00", tz="UTC"), 100.0)}},
            forming=None, now=now, state=state, dry_run=True,
            failed_coins=["BTC"], alerter=alerts.append,
            config={"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05},
        )
        sin = [a for a in alerts if a.get("reason") == "sin_velas" and a.get("hour") == hour]
        self.assertEqual(len(sin), 1)
        self.assertCountEqual(sin[0].get("coins") or [], ["TIA", "BTC"])
        self.assertNotIn("TIA", result["state"]["coin_fail_notice"])
        self.assertEqual(result["state"]["coin_fail_notice"].get("BTC"), "2026-12-20T12:00:00Z")

    def test_cache_flush_every_n_and_a_cut_resumes(self):
        from seg_live.pace import PACE
        from seg_live.run import build_market
        from seg_live.market_cache import read_cache
        idx = pd.date_range("2026-09-01", periods=1600, freq="h", tz="UTC")
        now = (idx[-1] + pd.Timedelta(hours=1, minutes=5)).to_pydatetime()
        now_ms = int(pd.Timestamp(now).timestamp() * 1000)
        floor_ms = (now_ms // 3_600_000) * 3_600_000
        PACE.events.clear()
        previous_limit = PACE.limit
        PACE.limit = 10 ** 9
        posts = []
        cut = {"on": True}

        def post(body, attempts=6):
            kind = body.get("type")
            if kind == "fundingHistory":
                return [
                    {"time": now_ms - 2 * 3_600_000, "fundingRate": "0.0001"},
                    {"time": now_ms - 3_600_000, "fundingRate": "0.0001"},
                ]
            if kind != "candleSnapshot":
                return []
            posts.append(body["req"])
            coins = []
            for req in posts:
                if req["coin"] not in coins:
                    coins.append(req["coin"])
            if cut["on"] and len(coins) > 4:
                raise SystemExit("corte")
            start = int(body["req"]["startTime"])
            end = int(body["req"]["endTime"])
            rows = []
            t = max(start, int(idx[0].timestamp() * 1000))
            while t < end and t <= floor_ms and len(rows) < 3000:
                rows.append({"t": t, "T": t + 3_600_000, "o": "100", "h": "101", "l": "99", "c": "100", "v": "1"})
                t += 3_600_000
            return rows

        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = {"SEG_LIVE_BASE": tmp, "SEG_MARKET_FLUSH_EVERY": "2"}
                with patch.dict(os.environ, env), patch("seg_live.hl.post", side_effect=post):
                    with self.assertRaises(SystemExit):
                        build_market(now)
                saved = list(read_cache(Path(tmp) / "market.json")["coins"])
                self.assertGreaterEqual(len(saved), 2)
                posts.clear()
                cut["on"] = False
                with patch.dict(os.environ, env), patch("seg_live.hl.post", side_effect=post):
                    frames, forming, errors, failed = build_market(now)
            self.assertTrue(forming)
            self.assertFalse(failed, errors)
            full = min(int(req["startTime"]) for req in posts)
            for coin in saved:
                starts = [int(req["startTime"]) for req in posts if req["coin"] == coin]
                self.assertTrue(starts, coin)
                self.assertGreater(min(starts), full, coin)
            self.assertTrue(any(req["coin"] == "BTC" for req in posts))
        finally:
            PACE.limit = previous_limit
            PACE.events.clear()


class DelistedTests(unittest.TestCase):
    cfg = {"capital_usd": 300, "risk_pct": 0.0035, "risk_usd": 1.05}

    def test_meta_map_reads_is_delisted(self):
        from seg_live.hl import meta_map
        payload = {"universe": [
            {"name": "BTC", "szDecimals": 5, "maxLeverage": 40, "isDelisted": False},
            {"name": "PNUT", "szDecimals": 1, "maxLeverage": 3, "isDelisted": True},
        ]}
        with patch("seg_live.hl.post", return_value=payload):
            got = meta_map()
        self.assertFalse(got["BTC"]["isDelisted"])
        self.assertTrue(got["PNUT"]["isDelisted"])
        self.assertEqual(got["PNUT"]["maxLeverage"], 3)

    def test_bad_meta_keeps_the_delisted_latch(self):
        from seg_live.run import load_sz
        stamp = "2026-12-16T16:10:00Z"
        base = empty_state()
        base["delisted_notice"] = {"FARTCOIN": stamp}
        alerts = []
        cases = {
            "exception": RuntimeError("caida"),
            "empty": {},
            "empty-universe": {"universe": []},
            "sparse": {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40}]},
        }
        for name, payload in cases.items():
            with self.subTest(name):
                def post(body, attempts=6, payload=payload):
                    if isinstance(payload, Exception):
                        raise payload
                    return payload

                with patch("seg_live.hl.post", side_effect=post):
                    _sz, delisted = load_sz()
                self.assertIsNone(delisted)
                state = json.loads(json.dumps(base))
                alerts.clear()
                result = run_once(
                    frames={}, forming=None,
                    now=datetime(2026, 12, 16, 17, 10, tzinfo=timezone.utc),
                    state=state, dry_run=True, delisted=delisted,
                    alerter=alerts.append, config=self.cfg,
                )
                self.assertEqual(result["state"]["delisted_notice"].get("FARTCOIN"), stamp)
                self.assertNotIn("FARTCOIN", result["state"].get("delisted_relist") or {})
                self.assertEqual([a for a in alerts if a.get("type") == "coin_delisted"], [])
        good = {"universe": [
            {"name": coin, "szDecimals": 1, "maxLeverage": 5, "isDelisted": coin == "FARTCOIN"}
            for coin in all_coins()
        ]}
        with patch("seg_live.hl.post", return_value=good):
            _sz, delisted = load_sz()
        self.assertEqual(delisted, ["FARTCOIN"])

    def test_delisted_coin_alerts_once_and_resets_when_listed(self):
        hour = "2026-12-16T14:00:00Z"
        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z", hour]
        state["coin_gaps"] = {
            hour: {"open": ["FARTCOIN"], "done": [], "gen": hour, "pending_alert": True},
        }
        state["coin_fail_notice"] = {"FARTCOIN": "2026-12-16T14:10:00Z"}
        alerts = []

        def once(now, current, names):
            alerts.clear()
            return run_once(
                frames={}, forming=None, now=now, state=current, dry_run=True,
                failed_coins=["FARTCOIN"], delisted=names, alerter=alerts.append,
                config=self.cfg,
            )

        first = once(datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc), state, ["FARTCOIN"])
        listed = [a for a in alerts if a.get("type") == "coin_delisted"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].get("coins"), ["FARTCOIN"])
        self.assertNotIn("priority", listed[0])
        self.assertFalse(any(a.get("type") == "signal_missed" for a in alerts))
        self.assertNotIn("FARTCOIN", first["state"]["coin_fail_notice"])
        gap = first["state"]["coin_gaps"].get(hour) or {}
        self.assertNotIn("FARTCOIN", gap.get("open") or [])
        self.assertEqual(first["state"]["positions"], [])
        second = once(datetime(2026, 12, 16, 17, 10, tzinfo=timezone.utc), first["state"], ["FARTCOIN"])
        self.assertEqual([a for a in alerts if a.get("type") == "coin_delisted"], [])
        relisted = once(datetime(2026, 12, 16, 18, 10, tzinfo=timezone.utc), second["state"], [])
        self.assertNotIn("FARTCOIN", relisted["state"]["delisted_notice"])
        self.assertEqual(
            relisted["state"]["delisted_relist"].get("FARTCOIN"), "2026-12-16T18:10:00Z",
        )
        remote = {"delisted_notice": {"FARTCOIN": "2026-12-16T16:10:00Z"}}
        merged = merge_live(relisted["state"], remote)
        self.assertNotIn("FARTCOIN", merged["delisted_notice"])
        self.assertIn("FARTCOIN", merged["delisted_relist"])
        merge_into(merged, remote)
        self.assertNotIn("FARTCOIN", merged["delisted_notice"])
        again = once(datetime(2026, 12, 16, 19, 10, tzinfo=timezone.utc), merged, ["FARTCOIN"])
        self.assertEqual(len([a for a in alerts if a.get("type") == "coin_delisted"]), 1)
        self.assertEqual(again["state"]["delisted_notice"].get("FARTCOIN"), "2026-12-16T19:10:00Z")

    def test_delisted_coin_does_not_open_an_entry(self):
        sig = _signal("FARTCOIN", "MEM_RSI_SHORT", pd.Timestamp("2026-12-16 15:00", tz="UTC"))
        sig["segment"] = "memes"
        alerts = []
        bar = _bar(pd.Timestamp("2026-12-16 15:00", tz="UTC"), 1.0)
        with patch("seg_live.engine.collect_signals", return_value=[sig]):
            result = run_once(
                frames={"FARTCOIN": {"1h": bar}},
                forming={"FARTCOIN": (pd.Timestamp("2026-12-16 16:00", tz="UTC"), 1.01)},
                now=datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc),
                state=empty_state(), dry_run=True, delisted=["FARTCOIN"],
                alerter=alerts.append, config=self.cfg,
                sz={"FARTCOIN": {"szDecimals": 1, "maxLeverage": 3}},
            )
        self.assertEqual(result["payloads"], [])
        self.assertEqual(result["state"]["positions"], [])
        self.assertFalse(any(a.get("type") == "signal_missed" for a in alerts))
        self.assertEqual(len([a for a in alerts if a.get("type") == "coin_delisted"]), 1)

    def test_open_position_in_a_delisted_coin_is_high_priority(self):
        state = empty_state()
        state["positions"] = [{
            "event_id": "e-pnut",
            "strategy": "MEM_RSI_SHORT",
            "coin": "PNUT",
            "side": -1,
            "side_name": "short",
            "size": 12.0,
            "dry_run": True,
            "tf": "1h",
            "exit_rule": "X3",
            "entry": 1.0,
            "atr": 0.1,
            "signal_time": "2026-12-16T12:00:00Z",
        }]
        alerts = []
        result = run_once(
            frames={}, forming=None,
            now=datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc),
            state=state, dry_run=True, delisted=["PNUT"],
            alerter=alerts.append, config=self.cfg,
        )
        listed = [a for a in alerts if a.get("type") == "coin_delisted"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["coins"], ["PNUT"])
        self.assertEqual(listed[0]["strategy"], "MEM_RSI_SHORT")
        self.assertEqual(listed[0]["side"], "short")
        self.assertEqual(listed[0]["size"], 12.0)
        self.assertEqual(listed[0]["priority"], "high")
        self.assertEqual(result["payloads"], [])
        self.assertEqual(result["state"]["positions"][0]["coin"], "PNUT")
        self.assertTrue(any("con posición" in line for line in result["logs"]))

    def test_legacy_pnut_state_is_pruned_without_a_missed_signal(self):
        self.assertNotIn("PNUT", all_coins())
        cfg = json.loads((Path(__file__).resolve().parent / "seg_live" / "config.json").read_text())
        self.assertNotIn("PNUT", cfg["pair_codes"])
        hour = "2026-12-16T14:00:00Z"
        state = empty_state()
        state["bars_done"] = ["2026-12-16T13:00:00Z", hour]
        state["coin_gaps"] = {
            hour: {"open": ["PNUT", "DOGE"], "done": ["PNUT"], "gen": hour, "pending_alert": True},
        }
        state["coin_fail_notice"] = {"PNUT": "2026-12-16T14:10:00Z", "DOGE": "2026-12-16T14:10:00Z"}
        alerts = []
        result = run_once(
            frames={}, forming=None,
            now=datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc),
            state=state, dry_run=True, failed_coins=["PNUT", "DOGE"],
            alerter=alerts.append, config=self.cfg,
        )
        self.assertNotIn("PNUT", result["state"]["coin_fail_notice"])
        self.assertIn("DOGE", result["state"]["coin_fail_notice"])
        gap = result["state"]["coin_gaps"].get(hour) or {}
        self.assertNotIn("PNUT", gap.get("open") or [])
        self.assertNotIn("PNUT", gap.get("done") or [])
        self.assertIn("DOGE", (gap.get("open") or []) + (gap.get("done") or []))
        self.assertFalse(any(
            a.get("type") == "signal_missed" and "PNUT" in (a.get("coins") or [])
            for a in alerts
        ))
        self.assertFalse(any(a.get("type") == "coin_delisted" for a in alerts))

    def test_alert_body_names_the_coins(self):
        from seg_live.run import alert_guard
        with patch("seg_guard.watch.post_alert", return_value="ok") as sent:
            alert_guard({
                "type": "signal_missed",
                "reason": "sin_velas",
                "coins": ["FARTCOIN", "WIF"],
                "hour": "2026-12-16T14:00:00Z",
                "dry_run": True,
                "at": "2026-12-16T16:05:00Z",
            })
            alert_guard({
                "type": "coin_delisted",
                "coin": "PNUT",
                "coins": ["PNUT"],
                "strategy": "MEM_RSI_SHORT",
                "side": "short",
                "size": 12,
                "priority": "high",
                "dry_run": True,
            })
        missed = sent.call_args_list[0].args[0]
        named = sent.call_args_list[1].args[0]
        self.assertEqual(missed["coins"], ["FARTCOIN", "WIF"])
        self.assertEqual(named["coins"], ["PNUT"])
        self.assertEqual(named["strategy"], "MEM_RSI_SHORT")
        self.assertEqual(named["side"], "short")
        self.assertEqual(named["size"], 12)
        self.assertEqual(named["priority"], "high")

    def test_build_market_does_not_download_a_delisted_coin(self):
        from seg_live.run import build_market
        calls = []

        def candles(coin, interval, start_ms, end_ms, now_ms=None):
            calls.append(coin)
            raise AssertionError(coin)

        with patch("seg_live.hl.candles", side_effect=candles):
            frames, forming, errors, failed = build_market(
                datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc),
                persist=False,
                skip=all_coins(),
            )
        self.assertEqual(calls, [])
        self.assertEqual(frames, {})
        self.assertEqual(failed, [])
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
