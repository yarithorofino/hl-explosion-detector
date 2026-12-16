#!/usr/bin/env python3
"""Piloto seg_v1. Sin red y sin webhook: paridad con el paper, tamaño, topes e idempotencia."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from seg_live.book import frame, levels_from_entry, manage_open, pending_signal, simulate
from seg_live.engine import empty_state, run_once
from seg_live.maker import chase_fill
from seg_live.payloads import apply_pair, code_status, dumps, entry_payload, exit_payload, pair_checklist, pair_code
from seg_live.schedule import bar_key
from seg_live.sizing import round_size, size_position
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
                sz=kw.get("sz"),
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
        self.assertEqual(cfg["capital_usd"] * cfg["risk_pct"], 4.5)
        self.assertEqual(cfg["max_positions"], 6)
        self.assertEqual(cfg["kill_r"], -10)


class PairMapTests(unittest.TestCase):
    def test_all_thirty_one_coins_use_the_cabinet_pair(self):
        cfg = json.loads((Path(__file__).resolve().parent / "seg_live" / "config.json").read_text())
        self.assertTrue(cfg["include_pair"])
        self.assertEqual(cfg["pair_field"], "pair")
        coins = all_coins()
        self.assertEqual(len(coins), 31)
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
        self.assertEqual(len(lines), 31)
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


if __name__ == "__main__":
    unittest.main()
