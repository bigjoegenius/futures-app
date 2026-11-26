"""
fetch_data.py — Downloads futures data from yfinance and stores it in SQLite.

Usage:
    python fetch_data.py              # Download daily data for all contracts
    python fetch_data.py --all        # Download ALL timeframes for all contracts
    python fetch_data.py --symbol ES=F  # Download just one contract
    python fetch_data.py --timeframe 1d # Download just one timeframe

How it works:
    1. Connects to yfinance and downloads OHLCV candle data
    2. Opens the SQLite database
    3. Inserts new candles (skips completed duplicates, refreshes the
       still-forming bar so its OHLC ends up correct after the session closes)
    4. Logs the fetch so we know when data was last updated
"""

import argparse
import importlib.util
import math
import os
import sqlite3
from datetime import datetime

import yfinance as yf

from futures_config import DB_PATH, FUTURES, TIMEFRAMES
from db_setup import create_database


# ── 1d hygiene (2026-10-10) ─────────────────────────────────────────────────
# yfinance's FORMING daily bar is labeled with the wall-clock date, so the
# Sunday-evening Globex open shows up as a Sunday bar and a CME-holiday session
# as a holiday-dated bar until midnight ET; the forming-bar UPSERT froze those
# stubs (and, after collector gaps, froze whole weekdays as partial bars, plus
# left every daily volume one session stale). yfinance's SETTLED history is the
# arbiter: it has no weekend/holiday stubs and folds those sessions into the
# next trading day's bar. So, for 1d only:
#   - weekend-dated bars are never stored;
#   - a still-forming bar dated on an NYSE holiday is held back (if yfinance
#     later settles a real bar for that date, e.g. 2025-01-09, the self-heal
#     below inserts it the next day);
#   - the trailing HEAL_ROWS_1D settled bars are re-UPSERTed on every fetch
#     (old values archived when the PRICE changed);
#   - a stored bar inside that window that yfinance no longer returns is moved
#     to candles_1d_quarantine (never deleted outright).
# Intraday timeframes are untouched — Sunday 18:00+ ET intraday bars are real.
HEAL_ROWS_1D = 10
QUARANTINE_TABLE = "candles_1d_quarantine"
_NYSE_HOLIDAYS = None


def nyse_holidays():
    """NYSE full-closure dates from the shared catalyst-etf calendar (by path);
    empty set if it can't be found (the next-day orphan sweep still cleans up)."""
    global _NYSE_HOLIDAYS
    if _NYSE_HOLIDAYS is None:
        _NYSE_HOLIDAYS = set()
        here = os.path.dirname(os.path.abspath(__file__))
        for path in (os.environ.get("FUTURES_MARKET_CAL", ""),
                     "/home/joe/catalyst-etf/market_calendar.py",
                     os.path.join(here, "..", "catalyst-etf", "market_calendar.py")):
            if path and os.path.exists(path):
                try:
                    spec = importlib.util.spec_from_file_location("futures_market_cal", path)
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    _NYSE_HOLIDAYS = set(mod.NYSE_HOLIDAYS)
                except Exception as e:
                    print(f"  WARNING: market calendar load failed ({path}): {e}")
                break
        if not _NYSE_HOLIDAYS:
            print("  WARNING: no NYSE holiday calendar — forming holiday bars not held back")
    return _NYSE_HOLIDAYS


def ensure_quarantine_table(conn):
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS {QUARANTINE_TABLE} (
            id INTEGER, symbol TEXT, timeframe TEXT, datetime TEXT, open REAL,
            high REAL, low REAL, close REAL, volume INTEGER,
            quarantined_at TEXT, reason TEXT, kind TEXT)""")


def quarantine_row(cursor, row, kind, reason):
    """Archive one candles row (id, symbol, timeframe, datetime, o, h, l, c, v)."""
    cursor.execute(
        f"INSERT INTO {QUARANTINE_TABLE} (id, symbol, timeframe, datetime, open, high, "
        "low, close, volume, quarantined_at, reason, kind) "
        "VALUES (?,?,?,?,?,?,?,?,?, datetime('now'), ?, ?)",
        (*tuple(row), reason, kind))


def fetch_and_store(symbol, name, timeframe, period, conn, force=False):
    """
    Download candle data for one contract + timeframe and save to database.

    yfinance includes the still-FORMING bar (today's daily candle mid-session,
    the current hour's 1h candle, ...). A plain INSERT would freeze that
    partial row at whatever the price was on first sight, so rows at or past
    the newest stored datetime are UPSERTed instead — the forming bar keeps
    getting refreshed on every fetch until its session closes. Daily bars get
    the extra 1d hygiene described above.

    Args:
        symbol:    yfinance ticker like "ES=F"
        name:      human name like "E-mini S&P 500"
        timeframe: interval like "1d" or "5m"
        period:    how far back to look like "max" or "7d"
        conn:      SQLite connection
        force:     UPSERT every fetched row (one-off repair mode)
    """
    try:
        ticker = yf.Ticker(symbol)
        data = ticker.history(period=period, interval=timeframe)

        if data.empty:
            print(f"  {symbol} ({timeframe}): no data returned")
            return 0

        cursor = conn.cursor()
        cursor.execute(
            "SELECT MAX(datetime) FROM candles WHERE symbol = ? AND timeframe = ?",
            (symbol, timeframe))
        last_dt = cursor.fetchone()[0]

        weekend_skipped = holiday_held = rows_healed = orphans = nan_skipped = 0
        heal_from = None
        if timeframe == "1d":
            keep = [ts.weekday() < 5 for ts in data.index]
            weekend_skipped = len(keep) - sum(keep)
            data = data[keep]
            if len(data) and data.index[-1].date() in nyse_holidays():
                data = data.iloc[:-1]
                holiday_held = 1
            if len(data) >= max(HEAL_ROWS_1D, 30):
                heal_from = data.index[-HEAL_ROWS_1D].strftime("%Y-%m-%d %H:%M:%S")
                ensure_quarantine_table(conn)

        rows_added = 0
        rows_updated = 0
        fmt = "%Y-%m-%d %H:%M:%S"

        for timestamp, row in data.iterrows():
            # yfinance sometimes returns an all-NaN row (e.g. CT=F/KC=F on
            # 2026-10-09); NaN can't go in the NOT NULL columns and used to
            # abort the whole symbol. Skip it (it still counts as "returned"
            # for the orphan sweep below, so a stored good bar isn't touched).
            if any(math.isnan(float(row[c])) for c in ("Open", "High", "Low", "Close")):
                nan_skipped += 1
                continue
            # Convert timestamp to a clean string
            dt_str = timestamp.strftime(fmt)
            values = (
                symbol,
                timeframe,
                dt_str,
                round(float(row["Open"]), 4),
                round(float(row["High"]), 4),
                round(float(row["Low"]), 4),
                round(float(row["Close"]), 4),
                0 if math.isnan(float(row["Volume"])) else int(row["Volume"]),
            )

            forming = last_dt is not None and dt_str >= last_dt
            healing = heal_from is not None and dt_str >= heal_from and not forming
            if healing:
                old = cursor.execute(
                    "SELECT id, symbol, timeframe, datetime, open, high, low, close, volume "
                    "FROM candles WHERE symbol=? AND timeframe=? AND datetime=?",
                    (symbol, timeframe, dt_str)).fetchone()
                if old is None:
                    rows_added += 1
                elif any(abs(old[4 + i] - values[3 + i]) > 1e-9 for i in range(4)):
                    quarantine_row(cursor, old, "healed",
                                   "price replaced by yfinance settled value (self-heal)")
                    rows_healed += 1

            if force or forming or healing:
                cursor.execute("""
                    INSERT INTO candles (symbol, timeframe, datetime, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, timeframe, datetime) DO UPDATE SET
                        open = excluded.open, high = excluded.high,
                        low = excluded.low, close = excluded.close,
                        volume = excluded.volume
                """, values)
                if not healing:          # healed rows were counted above
                    if last_dt is None or dt_str > last_dt:
                        rows_added += 1
                    else:
                        rows_updated += 1
            else:
                try:
                    cursor.execute("""
                        INSERT INTO candles (symbol, timeframe, datetime, open, high, low, close, volume)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, values)
                    rows_added += 1
                except sqlite3.IntegrityError:
                    # Duplicate row — already have this candle, skip it
                    pass

        # 1d orphan sweep: a stored bar inside the heal window that yfinance's
        # settled history no longer has (weekend/holiday stub) -> quarantine.
        if heal_from is not None:
            have = {ts.strftime(fmt) for ts in data.index}
            last_yf = max(have)
            for old in cursor.execute(
                    "SELECT id, symbol, timeframe, datetime, open, high, low, close, volume "
                    "FROM candles WHERE symbol=? AND timeframe='1d' AND datetime>=? "
                    "AND datetime<?", (symbol, heal_from, last_yf)).fetchall():
                if old[3] not in have:
                    quarantine_row(cursor, old, "orphan",
                                   "not in yfinance settled history (weekend/holiday stub)")
                    cursor.execute("DELETE FROM candles WHERE id=?", (old[0],))
                    orphans += 1

        # Update fetch log
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO fetch_log (symbol, timeframe, fetched_at, rows_added)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(symbol, timeframe)
            DO UPDATE SET fetched_at = ?, rows_added = ?
        """, (symbol, timeframe, now, rows_added, now, rows_added))

        conn.commit()
        extra = "".join(f", {n} {label}" for n, label in (
            (weekend_skipped, "weekend skipped"), (holiday_held, "holiday held"),
            (rows_healed, "healed"), (orphans, "orphans quarantined"),
            (nan_skipped, "NaN skipped")) if n)
        print(f"  {symbol:<10} {name:<28} {timeframe:<5} -> {rows_added} new, {rows_updated} refreshed{extra}")
        return rows_added

    except Exception as e:
        conn.rollback()   # never let a half-written symbol ride on the next commit
        print(f"  {symbol} ({timeframe}): ERROR - {e}")
        return 0


def main():
    parser = argparse.ArgumentParser(description="Download futures data from yfinance")
    parser.add_argument("--all", action="store_true",
                        help="Download ALL timeframes (not just daily)")
    parser.add_argument("--symbol", type=str, default=None,
                        help="Only fetch one symbol (e.g. ES=F)")
    parser.add_argument("--timeframe", type=str, default=None,
                        help="Only fetch one timeframe (e.g. 1d, 5m)")
    parser.add_argument("--force", action="store_true",
                        help="UPSERT every fetched row (one-off repair of frozen partial bars)")
    args = parser.parse_args()

    # Make sure the database exists
    create_database()

    # Decide which symbols to fetch
    if args.symbol:
        if args.symbol not in FUTURES:
            print(f"Unknown symbol: {args.symbol}")
            print(f"Available: {', '.join(FUTURES.keys())}")
            return
        symbols = {args.symbol: FUTURES[args.symbol]}
    else:
        symbols = FUTURES

    # Decide which timeframes to fetch
    if args.timeframe:
        if args.timeframe not in TIMEFRAMES:
            print(f"Unknown timeframe: {args.timeframe}")
            print(f"Available: {', '.join(TIMEFRAMES.keys())}")
            return
        timeframes = {args.timeframe: TIMEFRAMES[args.timeframe]}
    elif args.all:
        timeframes = TIMEFRAMES
    else:
        # Default: just daily data
        timeframes = {"1d": TIMEFRAMES["1d"]}

    # Connect to database
    conn = sqlite3.connect(DB_PATH)
    total_new = 0

    print()
    print("=" * 65)
    print("  FUTURES DATA DOWNLOADER")
    print(f"  Contracts: {len(symbols)}  |  Timeframes: {len(timeframes)}")
    print(f"  Started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 65)
    print()

    for tf_code, tf_info in timeframes.items():
        period = tf_info["max_period"]
        print(f"--- {tf_info['label']} ({tf_code}) — looking back {period} ---")

        for symbol, name in symbols.items():
            count = fetch_and_store(symbol, name, tf_code, period, conn,
                                    force=args.force)
            total_new += count

        print()

    conn.close()

    print("=" * 65)
    print(f"  DONE — {total_new} total new candles saved to {DB_PATH}")
    print("=" * 65)


if __name__ == "__main__":
    main()
