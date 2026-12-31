"""Tests for the silent paper books bb_delta_majors and bb_delta_pool."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bb_delta as bd
import paper
import paper_run

ROOT = Path(__file__).resolve().parent
FIX = ROOT / "tests" / "fixtures" / "bb_delta_slice.json.gz"
M = bd.M15


def _load():
    with gzip.open(FIX, "rt") as fh:
        return json.load(fh)


def _split(rows):
    hl = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in rows]
    bn = [{"t": r[0], "v": r[5], "tb": r[6]} for r in rows]
    return hl, bn


class DeltaParityTests(unittest.TestCase):
    def test_config(self):
        m = bd.BOOKS["bb_delta_majors"]
        p = bd.BOOKS["bb_delta_pool"]
        self.assertEqual(m["config_id"], "majors|short|combo_macd1h_delta|bb2.5|sl2.0|rr3")
        self.assertEqual(tuple(m["universe"]), ("BTC", "ETH", "SOL", "BNB", "XRP", "ADA"))
        self.assertEqual((m["sl_atr"], m["rr"]), (2.0, 3.0))
        self.assertEqual(p["config_id"], "pooled_crypto|short|combo_macd1h_delta|bb2.5|sl3.0|rr2")
        self.assertEqual(len(p["universe"]), 30)
        self.assertEqual((p["sl_atr"], p["rr"]), (3.0, 2.0))
        self.assertEqual(bd.MAX_HOLD_15M, 768)
        self.assertEqual(bd.BINANCE_SYMBOL["kPEPE"], "PEPEUSDT")
        self.assertEqual(bd.BINANCE_SYMBOL["kBONK"], "BONKUSDT")
        self.assertEqual(bd.BINANCE_SYMBOL["kSHIB"], "SHIBUSDT")
        self.assertEqual(bd.BINANCE_SYMBOL["kFLOKI"], "FLOKIUSDT")
        self.assertEqual(len(bd.BINANCE_SYMBOL), 28)
        self.assertNotIn("POPCAT", bd.BINANCE_SYMBOL)
        self.assertNotIn("FARTCOIN", bd.BINANCE_SYMBOL)

    def test_signal_parity_with_study_slice(self):
        fx = _load()
        total = 0
        preps = {}
        for coin, rows in fx["coins"].items():
            hl, bn = _split(rows)
            preps[coin] = bd.prepare(hl, bn, fx["grid_start_ms"], fx["end_ms"])
        for key, exp in fx["trades"].items():
            book, coin = key.split("|")
            res = bd.step({coin: preps[coin]}, paper.empty_book(book), bd.BOOKS[book],
                          process_from=fx["start_ms"], latest_closed=fx["end_ms"], universe=(coin,))
            got = sorted((paper.parse_iso(r["entry_time"]), float(r["entry"]), float(r["exit"]), r["exit_reason"])
                         for r in res["rows"] if r["status"] == "closed")
            # a study trade still open at the slice end is an open paper position, not a closed row
            still_open = {p["entry_t"]: p for p in res["positions"]}
            exp = [e for e in exp if not (e["entry_t"] in still_open and e["entry_t"] not in {g[0] for g in got}
                                          and abs(still_open[e["entry_t"]]["entry"] - e["entry"]) <= 1e-6 * e["entry"])]
            self.assertEqual(len(got), len(exp), key)
            for g, e in zip(got, exp):
                self.assertEqual(g[0], e["entry_t"], key)
                self.assertLessEqual(abs(g[1] - e["entry"]), 1e-6 * abs(e["entry"]), key)
                self.assertLessEqual(abs(g[2] - e["exit"]), 1e-6 * abs(e["exit"]), key)
                self.assertEqual(g[3], e["reason"], key)
                total += 1
            self.assertEqual(res["events"], [])
        self.assertGreaterEqual(total, 60)

    def test_hourly_catchup_matches_batch(self):
        """Hourly runs that replay the four 15m steps since the last run reproduce the batch."""
        fx = _load()
        coin = "SOL"
        book_name = "bb_delta_pool"
        hl, bn = _split(fx["coins"][coin])
        batch = bd.step({coin: bd.prepare(hl, bn, fx["grid_start_ms"], fx["end_ms"])}, paper.empty_book(book_name),
                        bd.BOOKS[book_name], process_from=fx["start_ms"], latest_closed=fx["end_ms"], universe=(coin,))
        by_t = {c["t"]: c for c in hl}
        book = paper.empty_book(book_name)
        rows = []
        T = fx["start_ms"] + 4 * M  # hourly run at an hour boundary
        while T <= fx["end_ms"] + M:
            latest = T - M
            last = book.get("last_processed_open_ms")
            pf = fx["start_ms"] if last is None else int(last) + M
            prep = bd.prepare([c for c in hl if c["t"] <= latest], [c for c in bn if c["t"] <= latest],
                              fx["grid_start_ms"], latest)
            fo = {coin: by_t[T]["o"]} if T in by_t else {}
            res = bd.step({coin: prep}, book, bd.BOOKS[book_name], process_from=pf, latest_closed=latest,
                          forming_t=T, forming_opens=fo, universe=(coin,))
            book["positions"] = res["positions"]
            book["last_processed_open_ms"] = latest
            rows += [r for r in res["rows"] if r["status"] == "closed"]
            T += 4 * M
        key = lambda r: (r["entry_time"], r["exit_time"], r["entry"], r["exit"], r["exit_reason"])
        want = sorted(map(key, [r for r in batch["rows"] if r["status"] == "closed"]))
        self.assertEqual(sorted(map(key, rows)), want)
        self.assertGreater(len(rows), 5)


class DeltaSizingExitTests(unittest.TestCase):
    def _run(self, book_name, bars_after, extra=None):
        coin = "BTC"
        t0 = 1_700_000_000_000 - (1_700_000_000_000 % bd.FOUR_H_MS)
        bars = [{"t": t0 + i * M, "o": 100.0, "h": 100.5, "l": 99.5, "c": 100.0, "v": 1.0} for i in range(3)]
        for i, (o, h, l, c) in enumerate(bars_after):
            bars.append({"t": t0 + (3 + i) * M, "o": o, "h": h, "l": l, "c": c, "v": 1.0})
        cfg = bd.BOOKS[book_name]
        pos = bd._open(coin, 100.0, t0 + 2 * M, {"atr": 2.0, "signal_t": t0 + M}, cfg["sl_atr"], cfg["rr"])
        pos.update({"last_checked_t": t0 + 2 * M, "hold_bars": 1})
        if extra:
            pos.update(extra)
        book = paper.empty_book(book_name)
        book["positions"] = [pos]
        prep = bd.prepare(bars, None, t0, bars[-1]["t"])
        res = bd.step({coin: prep}, book, cfg, process_from=t0 + 3 * M, latest_closed=bars[-1]["t"], universe=(coin,))
        return pos, res

    def test_sizing(self):
        pos, _ = self._run("bb_delta_majors", [(100.0, 100.2, 99.8, 100.0)])
        self.assertAlmostEqual(pos["stop"], 104.0)
        self.assertAlmostEqual(pos["tp"], 88.0)
        self.assertAlmostEqual(pos["size"] * 4.0, 25.0)
        pos, _ = self._run("bb_delta_pool", [(100.0, 100.2, 99.8, 100.0)])
        self.assertAlmostEqual(pos["stop"], 106.0)
        self.assertAlmostEqual(pos["tp"], 88.0)
        self.assertAlmostEqual(pos["size"] * 6.0, 25.0)

    def test_stop_and_tp(self):
        _, res = self._run("bb_delta_majors", [(100.0, 104.2, 99.0, 103.0)])
        c = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(c[0]["exit_reason"], "stop")
        self.assertAlmostEqual(float(c[0]["exit"]), 104.0)
        _, res = self._run("bb_delta_majors", [(99.0, 99.5, 87.0, 88.0)])
        c = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(c[0]["exit_reason"], "tp")
        self.assertAlmostEqual(float(c[0]["exit"]), 88.0)
        _, res = self._run("bb_delta_pool", [(100.0, 106.5, 87.0, 90.0)])
        c = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(c[0]["exit_reason"], "stop")

    def test_time_exit_768(self):
        _, res = self._run("bb_delta_pool", [(101.0, 101.2, 100.8, 101.0)], {"hold_bars": 768})
        c = [r for r in res["rows"] if r["status"] == "closed"]
        self.assertEqual(c[0]["exit_reason"], "time")
        self.assertAlmostEqual(float(c[0]["exit"]), 101.0)

    def test_missing_binance_blocks_signals_only(self):
        fx = _load()
        coin = "BTC"
        hl, bn = _split(fx["coins"][coin])
        prep = bd.prepare(hl, None, fx["grid_start_ms"], fx["end_ms"])
        res = bd.step({coin: prep}, paper.empty_book("bb_delta_pool"), bd.BOOKS["bb_delta_pool"],
                      process_from=fx["start_ms"], latest_closed=fx["end_ms"], universe=(coin,))
        self.assertEqual([r for r in res["rows"] if r["status"] == "closed"], [])
        self.assertEqual(res["positions"], [])
        # an open position is still managed to its stop without Binance data
        _, res2 = self._run("bb_delta_pool", [(100.0, 106.5, 99.0, 103.0)])
        self.assertEqual([r["exit_reason"] for r in res2["rows"]], ["stop"])


class DeltaSilenceTests(unittest.TestCase):
    def test_books_listed_for_weekly(self):
        for name in bd.BOOKS:
            self.assertIn(name, paper.BOOKS)

    def test_run_silent_and_persists(self):
        fx = _load()
        coin = "BTC"
        hl, bn = _split(fx["coins"][coin])
        now_ms = hl[-1]["t"] + M + 60_000
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(paper, "ROOT", Path(tmp)):
                for name in bd.BOOKS:
                    ev, changed, line = bd.run(name, {coin: hl}, {}, {coin: bn}, set(bd.POOL), set(), now_ms,
                                              fetch_funding=lambda *a: [])
                    self.assertEqual(ev, [])
                    self.assertTrue(changed)
                    book = paper.load_book(name)
                    self.assertTrue(book["silent"])
                    self.assertEqual(book["last_processed_open_ms"], now_ms - (now_ms % M) - M)
                    ev, changed, line = bd.run(name, {coin: hl}, {}, {coin: bn}, set(bd.POOL), set(), now_ms)
                    self.assertFalse(changed)

    def test_paper_run_never_posts_delta_events(self):
        src = (ROOT / "paper_run.py").read_text(encoding="utf-8")
        block = src[src.index("# bb_delta_majors / bb_delta_pool: SILENT"):src.index("if events:")]
        self.assertNotIn("events.extend", block)
        self.assertNotIn("post_webhook", block)
        self.assertIn("bb_delta.check_connectivity()", src)
        self.assertNotIn("binance_1h=bb_bn", src)

    def test_modules_have_no_order_calls(self):
        src = (ROOT / "bb_delta.py").read_text(encoding="utf-8").lower()
        for bad in ("post_webhook", "wundertrading", "detector.send", "/exchange"):
            self.assertNotIn(bad, src)

    def test_state_scripts(self):
        for name in ("scripts/save_state.sh", "scripts/restore_state.sh"):
            text = (ROOT / name).read_text(encoding="utf-8")
            for book in bd.BOOKS:
                self.assertIn(f"data/{book}/open.json", text, name)
                self.assertIn(f"data/{book}/trades.csv", text, name)

    def test_paused_books_unchanged(self):
        self.assertEqual(set(paper_run.PAUSED_BOOKS), {"c1_maker", "squeeze4h"})



class BinanceSpotV2Tests(unittest.TestCase):
    def test_fetch_spot_url_pagination_and_microseconds(self):
        import io, urllib.error
        calls = []
        base_t = 1700000000000

        def fake_opener(req, timeout=20):
            calls.append(req.full_url)
            if len(calls) == 1:
                # 1000 bars -> triggers second page; use microsecond ts on last bar to test normalization
                rows = [
                    [base_t + i * bd.M15, "10.0", "11.0", "9.5", "10.5", "100.0", 0, "0", 1, "60.0", "0", "0"]
                    for i in range(999)
                ]
                rows.append([(base_t + 999 * bd.M15) * 1000, "10.0", "11.0", "9.5", "10.5", "100.0", 0, "0", 1, "60.0", "0", "0"])
            else:
                rows = [
                    [base_t + 1000 * bd.M15, "10.5", "11.5", "10.0", "11.0", "120.0", 0, "0", 1, "70.0", "0", "0"],
                    [base_t + 1001 * bd.M15, "11.0", "12.0", "10.5", "11.5", "80.0", 0, "0", 1, "30.0", "0", "0"],
                ]
            payload = json.dumps(rows).encode("utf-8")

            class _Resp(io.BytesIO):
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): pass
            return _Resp(payload)

        out = bd.fetch_binance_15m("kPEPE", base_t, base_t + 1005 * bd.M15, opener=fake_opener)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith("https://data-api.binance.vision/api/v3/klines?"))
        self.assertIn("symbol=PEPEUSDT", calls[0])
        self.assertIn("limit=1000", calls[0])
        self.assertEqual(len(out), 1002)
        self.assertEqual(out[999]["t"], base_t + 999 * bd.M15)
        self.assertEqual(out[-1]["tb"], 30.0)
        self.assertEqual(out[-1]["v"], 80.0)

        # Unsupported spot coins return None without making any HTTP call
        self.assertIsNone(bd.fetch_binance_15m("POPCAT", base_t, base_t + bd.M15, opener=fake_opener))
        self.assertIsNone(bd.fetch_binance_15m("FARTCOIN", base_t, base_t + bd.M15, opener=fake_opener))
        self.assertEqual(len(calls), 2)

        # HTTP 451 raises cleanly
        def err_opener(req, timeout=20):
            raise urllib.error.HTTPError(req.full_url, 451, "Unavailable For Legal Reasons", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            bd.fetch_binance_15m("BTC", base_t, base_t + bd.M15, opener=err_opener)

    def test_check_connectivity_ok_and_451(self):
        import io, urllib.error

        def ok_opener(req, timeout=15):
            class _Resp(io.BytesIO):
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): pass
            return _Resp(b"{}")

        res_ok = bd.check_connectivity(opener=ok_opener)
        self.assertTrue(res_ok["api.hyperliquid.xyz"]["ok"])
        self.assertEqual(res_ok["api.hyperliquid.xyz"]["status"], 200)
        self.assertTrue(res_ok["data-api.binance.vision"]["ok"])
        self.assertEqual(res_ok["data-api.binance.vision"]["status"], 200)

        def blocked_opener(req, timeout=15):
            if "binance.vision" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 451, "Blocked", {}, None)
            class _Resp(io.BytesIO):
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): pass
            return _Resp(b"{}")

        res_blk = bd.check_connectivity(opener=blocked_opener)
        self.assertTrue(res_blk["api.hyperliquid.xyz"]["ok"])
        self.assertFalse(res_blk["data-api.binance.vision"]["ok"])
        self.assertEqual(res_blk["data-api.binance.vision"]["status"], 451)

    def test_kcoin_spot_1000x_scaling_parity(self):
        """Spot PEPEUSDT (1/1000th price, 1000x volume) produces identical signals and R on HL kPEPE."""
        fixture = Path(__file__).resolve().parent / "tests" / "fixtures" / "bb_delta_adx_slice.json.gz"
        with gzip.open(fixture, "rt") as f:
            fx = json.load(f)
        # Pick any coin with trades in the fixture and simulate 1/1000 spot quote vs 1x HL exec
        coin = next(iter(fx["coins"]))
        raw_bars = fx["coins"][coin]
        candles = [
            {"t": b[0], "o": b[1], "h": b[2], "l": b[3], "c": b[4], "v": b[5], "tb": b[6]}
            if isinstance(b, list) else b
            for b in raw_bars
        ]
        start_t = fx["grid_start_ms"]
        end_t = fx["end_ms"]
        spot_scaled = [
            {"t": c["t"], "o": c["o"] / 1000.0, "h": c["h"] / 1000.0, "l": c["l"] / 1000.0,
             "c": c["c"] / 1000.0, "v": c["v"] * 1000.0, "tb": c["tb"] * 1000.0}
            for c in candles
        ]
        p_orig = bd.prepare(candles, candles, start_t, end_t, with_adx=True)
        p_spot = bd.prepare(spot_scaled, spot_scaled, start_t, end_t, with_adx=True)
        p_spot["exec"] = {c["t"]: c for c in candles}
        cfg = dict(bd.BOOKS["bb_delta_adx_memes"], universe=(coin,))
        r_orig = bd.step({coin: p_orig}, {"positions": []}, cfg, process_from=fx["start_ms"], latest_closed=end_t, universe=[coin])
        r_spot = bd.step({coin: p_spot}, {"positions": []}, cfg, process_from=fx["start_ms"], latest_closed=end_t, universe=[coin])
        self.assertGreater(len([r for r in r_orig["rows"] if r["status"] == "closed"]), 0)
        c_orig = [r for r in r_orig["rows"] if r["status"] == "closed"]
        c_spot = [r for r in r_spot["rows"] if r["status"] == "closed"]
        self.assertEqual(len(c_orig), len(c_spot))
        for a, b in zip(c_orig, c_spot):
            self.assertEqual(a["entry_time"], b["entry_time"])
            self.assertEqual(a["exit_time"], b["exit_time"])
            self.assertAlmostEqual(float(a["r"]), float(b["r"]), places=4)


if __name__ == "__main__":
    unittest.main()
