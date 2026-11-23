#!/usr/bin/env python3
"""Four-way daily-cap historical study requested by Alex on 2026-11-23.

Universe: actual matched live fills for the current pair, live since 2026-10-25:
  - primary 42ecd00c / account1 (ATR>=35 short-only dyn)
  - control 26af14c5 / account2 (unfiltered dyn)

Rule replayed independently for each runner x cap:
  - day boundary: America/New_York (EST/EDT aware)
  - realized P&L accumulates by trade close time
  - once a kept trade pushes the day <= cap, no NEW signal after that close
    is kept for the rest of that NY day
  - signals already generated before the stop may complete and their P&L counts

This is a study only; it does not touch live runner config.
"""
import sys
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT = Path(r"C:\Users\alexy\.openclaw\workspace\JuneKCTrading")
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))

import atr_threshold_analysis_20261013 as atr

ET = ZoneInfo("America/New_York")
CAPS = (-70.0, -50.0)
RUNNERS = [
    ("PRIMARY 42ecd00c / account1 / ATR>=35 SHORT dyn", "account1", "42ecd00c"),
    ("CONTROL 26af14c5 / account2 / unfiltered dyn", "account2", "26af14c5"),
]


def summarize_plain(rows, pnl_key="trade_pnl"):
    n = len(rows)
    w = sum(1 for r in rows if r[pnl_key] > 0)
    l = sum(1 for r in rows if r[pnl_key] < 0)
    z = n - w - l
    pnl = sum(r[pnl_key] for r in rows)
    return {"n": n, "w": w, "l": l, "z": z, "pnl": pnl, "avg": pnl / n if n else 0.0}


def fmt_plain(s):
    return (f"{s['n']:3d} trades ({s['w']}W/{s['l']}L/{s['z']}Z) "
            f"P&L {s['pnl']:+9.2f}, avg {s['avg']:+6.2f}")


def et_day(dt):
    return dt.astimezone(ET).date()


def apply_daily_cap(rows, cap):
    """Return kept, skipped, stop_events for cap expressed as a negative value."""
    by_close = sorted(rows, key=lambda r: (r["trade_close"], r["ts"]))
    realized_by_day = defaultdict(float)
    stopped_at = {}
    kept, skipped = [], []

    for row in by_close:
        signal_day = et_day(row["ts"])
        stop_ts = stopped_at.get(signal_day)
        if stop_ts is not None and row["ts"] > stop_ts:
            skipped.append(row)
            continue

        kept.append(row)
        close_day = et_day(row["trade_close"])
        realized_by_day[close_day] += row["trade_pnl"]
        if realized_by_day[close_day] <= cap and close_day not in stopped_at:
            stopped_at[close_day] = row["trade_close"]

    stop_events = [
        {"day": day, "stopped_at": stopped_at[day], "realized": realized_by_day[day]}
        for day in sorted(stopped_at)
    ]
    return kept, skipped, stop_events


def day_pnl(rows):
    out = defaultdict(float)
    for row in rows:
        out[et_day(row["trade_close"])] += row["trade_pnl"]
    return out


def main():
    print("Daily cap study — current pair actual matched live fills")
    print("Rule: NY-day realized P&L; after cap, skip NEW signals; open/signal-existing trades finish")
    print("Caps tested independently on BOTH runners: -70 and -50 points\n")

    for title, account, exp_id in RUNNERS:
        signals = atr.load_signals(exp_id)
        deals = atr.load_deals(account)
        rows = [r for r in atr.match_trades(signals, deals)
                if r["direction"] in ("LONG", "SHORT")]
        rows.sort(key=lambda r: (r["trade_close"], r["ts"]))
        base = summarize_plain(rows)
        base_days = day_pnl(rows)

        print("=" * 96)
        print(title)
        print(f"matched trades: {len(rows)} | baseline: {fmt_plain(base)}")

        for cap in CAPS:
            kept, skipped, stops = apply_daily_cap(rows, cap)
            ks = summarize_plain(kept)
            ss = summarize_plain(skipped)
            capped_days = day_pnl(kept)
            print(f"\n  cap {cap:+.0f} pts")
            print(f"    kept    : {fmt_plain(ks)} | delta vs baseline {ks['pnl'] - base['pnl']:+.2f}")
            print(f"    skipped : {fmt_plain(ss)}")
            print(f"    stop days: {len(stops)}")
            for ev in stops:
                d = ev["day"]
                print(
                    f"      {d} stopped {ev['stopped_at'].astimezone(ET):%H:%M ET} "
                    f"realized {ev['realized']:+.2f} | baseline day {base_days.get(d, 0.0):+.2f} "
                    f"-> capped day {capped_days.get(d, 0.0):+.2f}"
                )
            if skipped:
                worst_clipped = sorted(skipped, key=lambda r: r["trade_pnl"])[:3]
                best_clipped = sorted(skipped, key=lambda r: r["trade_pnl"], reverse=True)[:3]
                print("    largest clipped losses:")
                for r in worst_clipped:
                    print(f"      {r['signal_id']} {r['direction']:5s} close {r['trade_close'].astimezone(ET):%Y-%m-%d %H:%M ET} pnl {r['trade_pnl']:+.2f}")
                print("    largest clipped wins:")
                for r in best_clipped:
                    print(f"      {r['signal_id']} {r['direction']:5s} close {r['trade_close'].astimezone(ET):%Y-%m-%d %H:%M ET} pnl {r['trade_pnl']:+.2f}")
        print()


if __name__ == "__main__":
    main()
