#!/usr/bin/env python3
"""Full on-file-history daily-cap study requested by Alex on 2026-11-23.

Extends scripts/daily_cap_study_20261123.py beyond the current experiment pair.
Universe:
  - every deduplicated logged 3-min KC bar currently on file
  - live prev-band trigger replay with dynamic exit management (bt.run(..., "prev", True))
  - CONTROL = all replayed trades (unfiltered dyn)
  - PRIMARY = SHORT trades with signal-bar ATR >= 35

Cap replay, independently for each runner slice x cap:
  - America/New_York day boundary
  - realized P&L accumulates by trade close time
  - once kept daily realized P&L <= cap, skip NEW signals after that stop event
  - signals generated before the stop can complete

Study only; no live config/runner changes.
"""
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
sys.path.insert(0, str(ROOT))

import backtest_trigger_tmp as bt
import backtest_100dma as dma

NY = ZoneInfo("America/New_York")
CAPS = (70.0, 50.0)  # positive magnitude; trigger is realized <= -cap
ATR_MIN = 35.0


def day_key(ts_str):
    return datetime.fromisoformat(ts_str).astimezone(NY).date()


def summarize(trades):
    n = len(trades)
    w = sum(1 for t in trades if t["pnl"] > 0)
    l = sum(1 for t in trades if t["pnl"] < 0)
    z = n - w - l
    pnl = sum(t["pnl"] for t in trades)
    return {"n": n, "w": w, "l": l, "z": z, "pnl": pnl, "avg": pnl / n if n else 0.0}


def fmt(s):
    return (f"{s['n']:4d} trades ({s['w']}W/{s['l']}L/{s['z']}Z) "
            f"P&L {s['pnl']:+10.1f}, avg {s['avg']:+6.2f}")


def apply_daily_cap(trades, cap):
    by_exit = sorted(trades, key=lambda t: (t["exit_ts"], t["sig_ts"]))
    realized = defaultdict(float)
    stopped_at = {}
    kept, skipped = [], []
    for t in by_exit:
        sig_day = day_key(t["sig_ts"])
        stop_ts = stopped_at.get(sig_day)
        if stop_ts is not None and t["sig_ts"] > stop_ts:
            skipped.append(t)
            continue
        kept.append(t)
        exit_day = day_key(t["exit_ts"])
        realized[exit_day] += t["pnl"]
        if realized[exit_day] <= -cap and exit_day not in stopped_at:
            stopped_at[exit_day] = t["exit_ts"]
    events = [
        {"day": d, "stopped_at": stopped_at[d], "realized": realized[d]}
        for d in sorted(stopped_at)
    ]
    return kept, skipped, events


def day_pnl(trades):
    out = defaultdict(float)
    for t in trades:
        out[day_key(t["exit_ts"])] += t["pnl"]
    return out


def month_pnl(trades):
    out = defaultdict(float)
    for t in trades:
        d = day_key(t["exit_ts"])
        out[f"{d.year:04d}-{d.month:02d}"] += t["pnl"]
    return out


def report(label, trades):
    base = summarize(trades)
    base_days = day_pnl(trades)
    print("=" * 100)
    print(label)
    print(f"baseline: {fmt(base)}")

    for cap in CAPS:
        kept, skipped, events = apply_daily_cap(trades, cap)
        ks, ss = summarize(kept), summarize(skipped)
        capped_days = day_pnl(kept)
        improvements = sorted(
            ((d, base_days.get(d, 0.0), capped_days.get(d, 0.0)) for d in {e["day"] for e in events}),
            key=lambda x: x[2] - x[1],
            reverse=True,
        )
        print(f"\n  cap -{cap:.0f} pts")
        print(f"    kept    : {fmt(ks)} | delta {ks['pnl'] - base['pnl']:+.1f}")
        print(f"    skipped : {fmt(ss)}")
        print(f"    stop days: {len(events)}")
        base_months = month_pnl(trades)
        capped_months = month_pnl(kept)
        print("    monthly P&L (baseline -> capped):")
        for m in sorted(base_months):
            b = base_months.get(m, 0.0)
            c = capped_months.get(m, 0.0)
            print(f"      {m}: {b:+9.1f} -> {c:+9.1f} (delta {c-b:+8.1f})")
        print("    biggest day-level improvements:")
        for d, b, c in improvements[:8]:
            ev = next(e for e in events if e["day"] == d)
            stop_local = datetime.fromisoformat(ev["stopped_at"]).astimezone(NY)
            print(f"      {d}: baseline {b:+9.1f} -> capped {c:+9.1f} "
                  f"(improve {c-b:+9.1f}; stopped {stop_local:%H:%M} ET at {ev['realized']:+.1f})")
        clipped_wins = [t for t in skipped if t["pnl"] > 0]
        if clipped_wins:
            top_wins = sorted(clipped_wins, key=lambda t: t["pnl"], reverse=True)[:5]
            print("    largest wins clipped:")
            for t in top_wins:
                print(f"      {t['sig_ts'][:16]} {t['dir']:5s} exit {t['exit_ts'][:16]} pnl {t['pnl']:+.1f}")
        else:
            print("    largest wins clipped: none")
    print()


def main():
    bars = dma.load_all_bars()
    print("Full on-file-history daily cap study (bar replay, dynamic exits)")
    print(f"bars: {len(bars)}  {bars[0]['ts_str']} .. {bars[-1]['ts_str']}")
    result = bt.run(bars, "prev", True)
    trades = result["trades"]
    atr_map = {b["ts_str"]: b["atr"] for b in bars}
    primary = [t for t in trades if t["dir"] == "SHORT" and (atr_map.get(t["sig_ts"]) or 0) >= ATR_MIN]
    print(f"replay: raw signals={result['signals']} rr-rejected={result['skipped_rr']} "
          f"expired={result['expired']} closed trades={len(trades)}")
    print(f"control slice: all trades | primary slice: SHORT + ATR>={ATR_MIN:g}\n")
    report("CONTROL / unfiltered dyn / full on-file history", trades)
    report("PRIMARY / ATR>=35 SHORT dyn / full on-file history", primary)


if __name__ == "__main__":
    main()
