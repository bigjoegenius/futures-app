#!/usr/bin/env python3
"""
One-off 1d repair (2026-10-10): make futures.db timeframe='1d' match yfinance's
SETTLED daily history, archiving every row it changes or removes in
candles_1d_quarantine (restorable — nothing is dropped outright).

  holiday_stub   stored bar on an NYSE holiday that settled history lacks
  orphan         any other stored weekday bar settled history lacks
  frozen_partial OHLC differs (frozen forming bar, e.g. 2026-08-03/08-04)
  gc_reroll      GC=F OHLC differs (thin near-expiry contract vs front month)
  volume_lag     OHLC equal, volume differs (volume one session stale)

Run INSIDE the collector lock so the hourly fetch can't interleave:
  flock -w 600 ~/futures-app/fetch.lock python3 repair_1d_20261010.py          # dry run
  flock -w 600 ~/futures-app/fetch.lock python3 repair_1d_20261010.py --apply
"""
import argparse
import math
import sqlite3
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

import yfinance as yf

from fetch_data import ensure_quarantine_table, nyse_holidays, quarantine_row
from futures_config import DB_PATH, FUTURES

ET = ZoneInfo("America/New_York")
FMT = "%Y-%m-%d %H:%M:%S"
COLS = "id, symbol, timeframe, datetime, open, high, low, close, volume"


def settled_bars(sym, today):
    """(bars, nan_dates): yfinance's all-NaN rows are unusable but still mean
    "yfinance has a session here", so they are neither written nor orphaned."""
    h = yf.Ticker(sym).history(period="max", interval="1d")
    out, nan_dates = {}, set()
    for ts, r in h.iterrows():
        if ts.weekday() >= 5 or ts.strftime("%Y-%m-%d") >= today:
            continue
        if any(math.isnan(float(r[c])) for c in ("Open", "High", "Low", "Close")):
            nan_dates.add(ts.strftime(FMT))
            continue
        vol = float(r["Volume"])
        out[ts.strftime(FMT)] = (round(float(r["Open"]), 4), round(float(r["High"]), 4),
                                 round(float(r["Low"]), 4), round(float(r["Close"]), 4),
                                 0 if math.isnan(vol) else int(vol))
    return out, nan_dates


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    today = datetime.now(ET).date().isoformat()
    hol = {d.isoformat() for d in nyse_holidays()}
    con = sqlite3.connect(DB_PATH, timeout=60)
    con.execute("PRAGMA busy_timeout=60000")
    ensure_quarantine_table(con)
    con.commit()
    total = Counter()
    for sym in FUTURES:
        yfd, nan_dates = settled_bars(sym, today)
        if len(yfd) < 1000:
            print(f"{sym:7} SKIP — yfinance returned only {len(yfd)} settled bars")
            continue
        last_yf = max(yfd)
        cur = con.cursor()
        if args.apply:
            cur.execute("BEGIN IMMEDIATE")
        stored = {r[3]: r for r in cur.execute(
            f"SELECT {COLS} FROM candles WHERE symbol=? AND timeframe='1d'", (sym,))}
        n = Counter()
        for dt, old in sorted(stored.items()):
            if dt >= today[:10]:
                continue
            if dt not in yfd:
                if dt > last_yf or dt in nan_dates:
                    continue
                kind = "holiday_stub" if dt[:10] in hol else "orphan"
                n[kind] += 1
                if args.apply:
                    quarantine_row(cur, old, kind, "repair 2026-10-10: not in yfinance settled history")
                    cur.execute("DELETE FROM candles WHERE id=?", (old[0],))
                continue
            new = yfd[dt]
            price = any(abs(old[4 + i] - new[i]) > 1e-9 for i in range(4))
            if not price and old[8] == new[4]:
                continue
            kind = ("gc_reroll" if sym == "GC=F" else "frozen_partial") if price else "volume_lag"
            n[kind] += 1
            if args.apply:
                quarantine_row(cur, old, kind, "repair 2026-10-10: replaced by yfinance settled value")
                cur.execute("UPDATE candles SET open=?, high=?, low=?, close=?, volume=? WHERE id=?",
                            (*new, old[0]))
        for dt, new in yfd.items():
            if dt not in stored:
                n["missing_inserted"] += 1
                if args.apply:
                    cur.execute("INSERT INTO candles (symbol, timeframe, datetime, open, high, low, "
                                "close, volume) VALUES (?, '1d', ?, ?, ?, ?, ?, ?)", (sym, dt, *new))
        if args.apply:
            con.commit()
        total.update(n)
        print(f"{sym:7} " + (", ".join(f"{k}={v}" for k, v in sorted(n.items())) or "clean"),
              flush=True)
    print(("APPLIED " if args.apply else "DRY RUN ") + ", ".join(f"{k}={v}" for k, v in sorted(total.items())))
    con.close()


if __name__ == "__main__":
    main()
