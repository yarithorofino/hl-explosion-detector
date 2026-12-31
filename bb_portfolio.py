#!/usr/bin/env python3
"""Portfolio limits and review criteria for the silent upper-BB short paper books.

Frozen specification: docs/FROZEN_RULES_v2.md (supersedes v1 before trade #1)
sha256 a1debd135bef85dc6c51a8edbaa8d09df2bf9b8c0f51b071ed17afa8dc503d51

- Each book: 10,000 USDC, fixed risk 25 USDC per trade (0.25%), no compounding.
- Max 10 open positions per book; a signal while full is skipped permanently.
- Max gross open notional 5 x current marked book equity.
- Daily stop: UTC day; if marked equity (realized + unrealized, costs, funding) falls to
  or below 4.5% under the day's starting equity, no new entries for the rest of that day.
- Review criteria are evaluated and logged in the book state only; they never block entries
  automatically and never send anything.
"""
import csv
import math
from datetime import datetime, timezone
from pathlib import Path

import paper

FROZEN_RULES_VERSION = "v2"
FROZEN_RULES_FILE = "docs/FROZEN_RULES_v2.md"
FROZEN_SHA256 = "a1debd135bef85dc6c51a8edbaa8d09df2bf9b8c0f51b071ed17afa8dc503d51"
START_EQUITY = 10_000.0
RISK_USD = 25.0
MAX_POSITIONS = 10
MAX_GROSS_MULT = 5.0
DAILY_STOP = 0.045
DD_PAUSE = 0.15
DAY_MS = 86_400_000
MEMES = frozenset({"DOGE", "kPEPE", "kBONK", "WIF", "kSHIB", "kFLOKI", "POPCAT", "BOME", "FARTCOIN", "MEME"})
BOOKS = ("bb_upper_short", "bb_delta_majors", "bb_delta_pool", "bb_delta_adx_memes")

REVIEW_CRITERIA = {
    "review_at_closed_trades": [40, 60, 80],
    "review_every_additional": 20,
    "pause_if_profit_factor_below": 1.0,
    "drawdown_pause_pct": 15.0,
    "consider_live_min_closed_trades": 80,
    "consider_live_profit_factor_above": 1.2,
    "note": "Logged only. A pause or a move to live trading is Yarith's explicit decision.",
}


def fee_rate(coin):
    """All-in cost per side: 0.16% memes, 0.10% majors and midcaps."""
    return 0.0016 if coin in MEMES else 0.0010


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def day_of(ms):
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d")


def closed_net(rows):
    out = []
    for r in rows or []:
        if r.get("status") != "closed":
            continue
        v = _f(r.get("net_pnl"))
        if v is not None:
            out.append((paper.parse_iso(r.get("exit_time")), v, r))
    return out


class Ledger:
    """Mutable portfolio state carried across bars and runs."""

    def __init__(self, state=None, closed_rows=None):
        st = dict(state or {})
        self.realized = sum(v for _, v, _ in closed_net(closed_rows))
        self.closed_rows = list(closed_rows or [])
        self.day = st.get("day_utc")
        self.day_start = st.get("day_start_equity")
        self.blocked = bool(st.get("daily_blocked"))
        self.peak = st.get("peak_equity") or START_EQUITY
        self.equity = st.get("equity")
        self.daily_stop_days = list(st.get("daily_stop_days") or [])
        self.skipped = dict(st.get("skipped") or {})
        self.last_marks = dict(st.get("last_marks") or {})
        self.review_log = list(st.get("review_log") or [])

    # --- equity -----------------------------------------------------------
    def marked_equity(self, positions, marks):
        eq = START_EQUITY + self.realized
        for pos in positions:
            coin = pos["coin"]
            m = marks.get(coin)
            if m is None:
                m = self.last_marks.get(coin, pos["entry"])
            size = float(pos["size"])
            gross = (float(pos["entry"]) - float(m)) * size  # short
            fees = fee_rate(coin) * size * (float(pos["entry"]) + float(m))
            eq += gross - fees
        return eq

    def on_close(self, row):
        v = _f(row.get("net_pnl"))
        if v is not None:
            self.realized += v
        self.closed_rows.append(row)

    def check_day(self, ms, eq=None):
        """Roll the UTC day at instant ms; the day's starting equity is the latest marked equity."""
        day = day_of(ms)
        if self.day != day:
            self.day = day
            base = eq if eq is not None else self.equity
            self.day_start = base if base is not None else START_EQUITY + self.realized
            self.blocked = False

    def start_bar(self, open_ms):
        """Called at the open of a bar, before entries."""
        self.check_day(open_ms)

    def mark_bar(self, close_ms, positions, marks):
        """Update equity at a bar close (close_ms = instant of the close)."""
        for c, m in marks.items():
            if m is not None:
                self.last_marks[c] = m
        eq = self.marked_equity(positions, marks)
        self.equity = eq
        self.check_day(close_ms - 1, eq)
        day = self.day
        if self.day_start is not None and eq <= self.day_start * (1.0 - DAILY_STOP) and not self.blocked:
            self.blocked = True
            if day not in self.daily_stop_days:
                self.daily_stop_days.append(day)
        if eq > self.peak:
            self.peak = eq

    # --- entry gates ------------------------------------------------------
    def entry_block(self, positions, new_notional):
        if self.blocked:
            return "skipped_daily_stop"
        if len(positions) >= MAX_POSITIONS:
            return "skipped_cap"
        gross = sum(float(p["size"]) * float(p["entry"]) for p in positions)
        eq = self.equity if self.equity is not None else self.marked_equity(positions, {})
        if gross + new_notional > MAX_GROSS_MULT * eq:
            return "skipped_gross"
        return None

    def note_skip(self, reason):
        self.skipped[reason] = int(self.skipped.get(reason, 0)) + 1

    # --- review (log only) ------------------------------------------------
    def review(self):
        closed = closed_net(self.closed_rows)
        n = len(closed)
        wins = sum(v for _, v, _ in closed if v > 0)
        losses = -sum(v for _, v, _ in closed if v < 0)
        pf = (wins / losses) if losses > 0 else (None if wins == 0 else float("inf"))
        eq = self.equity if self.equity is not None else START_EQUITY + self.realized
        peak = max(self.peak, eq)
        dd = (peak - eq) / peak if peak > 0 else 0.0
        checkpoints = [40, 60, 80] + list(range(100, n + 1, 20))
        reached = [c for c in checkpoints if n >= c]
        flags = []
        if reached and pf is not None and pf < 1.0:
            flags.append(f"pause_review_pf_below_1_at_{reached[-1]}")
        if dd > DD_PAUSE:
            flags.append("drawdown_pause_over_15pct")
        consider = n >= 80 and pf is not None and pf > 1.2 and not flags
        status = "review_flag" if flags else ("consider_live_candidate" if consider else "running")
        for f in flags:
            if f not in self.review_log:
                self.review_log.append(f)
        return {
            "status": status,
            "closed_trades": n,
            "wins": sum(1 for _, v, _ in closed if v > 0),
            "losses": sum(1 for _, v, _ in closed if v <= 0),
            "profit_factor_usdc": None if pf is None else (round(pf, 4) if math.isfinite(pf) else "inf"),
            "net_pnl_usdc": round(sum(v for _, v, _ in closed), 4),
            "equity_usdc": round(eq, 4),
            "peak_equity_usdc": round(peak, 4),
            "drawdown_pct": round(100.0 * dd, 4),
            "last_checkpoint": reached[-1] if reached else None,
            "flags": flags,
            "consider_live": consider,
            "automatic_action": "none (log only)",
        }

    def state(self):
        return {
            "frozen_rules_version": FROZEN_RULES_VERSION,
            "frozen_rules_file": FROZEN_RULES_FILE,
            "frozen_rules_sha256": FROZEN_SHA256,
            "start_equity_usdc": START_EQUITY,
            "risk_usd": RISK_USD,
            "max_positions": MAX_POSITIONS,
            "max_gross_mult": MAX_GROSS_MULT,
            "daily_stop_pct": 100.0 * DAILY_STOP,
            "day_utc": self.day,
            "day_start_equity": None if self.day_start is None else round(self.day_start, 6),
            "daily_blocked": self.blocked,
            "daily_stop_days": self.daily_stop_days[-60:],
            "equity": None if self.equity is None else round(self.equity, 6),
            "peak_equity": round(self.peak, 6),
            "realized_usdc": round(self.realized, 6),
            "skipped": self.skipped,
            "last_marks": {k: v for k, v in self.last_marks.items()},
            "review_criteria": REVIEW_CRITERIA,
            "review": self.review(),
            "review_log": self.review_log,
        }


def load_ledger(name, book):
    rows = paper.read_trades(name)
    return Ledger(book.get("portfolio"), rows)


def fee_adjust_row(row):
    """Re-cost a closed row from paper's flat fee to the frozen per-segment cost."""
    if row.get("status") != "closed":
        return row
    size = _f(row.get("size_coins")); entry = _f(row.get("entry")); exit_ = _f(row.get("exit"))
    gross = _f(row.get("gross_pnl"))
    if None in (size, entry, exit_, gross):
        return row
    fees = fee_rate(row.get("coin")) * size * (entry + exit_)
    fund = _f(row.get("funding_pnl")) or 0.0
    net = gross - fees + fund
    row["fees"] = paper.csv_num(fees)
    row["net_pnl"] = paper.csv_num(net)
    risk = _f(row.get("risk_usd")) or RISK_USD
    row["r"] = paper.csv_num(net / risk if risk else None)
    return row
