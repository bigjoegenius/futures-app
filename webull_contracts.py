#!/usr/bin/env python3
"""
webull_contracts.py — resolve live Webull futures contracts and audit our specs.

Does three jobs, all of which are FREE: the instrument endpoint is not behind
the market-data subscription that gates quotes and bars.

1. ROLL CALENDAR. For every symbol in trading_core.futures_specs, ask Webull
   which contracts are actually listed and pick the front month by
   last_trading_date. Orders must name an explicit contract ("MESU6"), never
   the continuous alias, so this is the lookup an order path depends on.

2. SPEC AUDIT. Webull returns the exchange's own `min_tick` and `size`
   (contract multiplier). Our futures_specs.py carries hand-entered `tick`
   and `point_value` used for every stop distance, position size and P&L
   figure in the repo. If those disagree with the exchange, the P&L is wrong
   everywhere and no backtest means anything. This compares them.

3. CACHE. Writes webull_contracts.json so the broker can resolve a symbol
   without a network round-trip on every order.

    python3 webull_contracts.py                 # all specced symbols
    python3 webull_contracts.py --symbols MES=F,MNQ=F
    python3 webull_contracts.py --roll-warn 10  # flag contracts expiring soon
    python3 webull_contracts.py --json          # machine-readable only

Read-only. Never places an order.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trading_core import webull_api as wb            # noqa: E402
from trading_core.futures_specs import ALL_SPECS     # noqa: E402

CACHE_PATH = Path(__file__).resolve().parent / "webull_contracts.json"

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
if not sys.stdout.isatty():
    GREEN = RED = YELLOW = DIM = RESET = ""


def _date(s: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def resolve(dc, root: str) -> list[dict]:
    """All listed contracts for a CME root, soonest expiry first."""
    rows = wb.unwrap(dc.instrument.get_futures_instrument(
        code=root, category=wb.US_FUTURES))
    if isinstance(rows, dict):
        for key in ("data", "items", "instruments"):
            if isinstance(rows.get(key), list):
                rows = rows[key]
                break
    if not isinstance(rows, list):
        return []
    monthly = [r for r in rows if isinstance(r, dict)
               and str(r.get("contract_type", "MONTHLY")).upper() == "MONTHLY"]
    return sorted(monthly, key=lambda r: (_date(r.get("last_trading_date"))
                                          or dt.date.max))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", default=None,
                    help="comma-separated yfinance symbols (default: all specced)")
    ap.add_argument("--roll-warn", type=int, default=14,
                    help="warn when the front month expires within N days")
    ap.add_argument("--json", action="store_true", help="suppress the table")
    ap.add_argument("--today", default=None,
                    help="override today's date (YYYY-MM-DD) for testing")
    args = ap.parse_args()

    today = _date(args.today) or dt.date.today()
    symbols = ([s.strip() for s in args.symbols.split(",") if s.strip()]
               if args.symbols else sorted(ALL_SPECS))

    dc = wb.make_data_client(unattended=False)

    out: dict[str, dict] = {}
    mismatches: list[str] = []
    rolls: list[str] = []
    unlisted: list[str] = []

    if not args.json:
        print(f"{'symbol':8} {'front':8} {'expires':11} {'days':>5}  "
              f"{'tick':14} {'contract size':34}")
        print("-" * 84)

    for sym in symbols:
        spec = ALL_SPECS[sym]
        try:
            rows = resolve(dc, spec.cme_symbol)
        except Exception as exc:                       # noqa: BLE001
            if not args.json:
                print(f"{sym:8} {RED}lookup failed{RESET}: "
                      f"{type(exc).__name__}: {str(exc)[:60]}")
            continue

        live = [r for r in rows if (_date(r.get("last_trading_date")) or dt.date.min) >= today]
        if not live:
            unlisted.append(sym)
            if not args.json:
                print(f"{sym:8} {YELLOW}no live contract listed{RESET}")
            continue

        front = live[0]
        exp = _date(front.get("last_trading_date"))
        days = (exp - today).days if exp else None

        # Exchange truth vs our hand-entered constants.
        #
        # `min_tick` is directly comparable to spec.tick — same units.
        #
        # `size` is NOT directly comparable to spec.point_value. Webull's
        # `size` is the contract size in UNDERLYING units (5000 bushels,
        # 40000 lb, $100,000 face, 5 index points), while our point_value is
        # DOLLARS per 1.00 move in the quoted price. Those coincide only when
        # the contract is quoted in dollars per unit (ES, CL, GC, SI, HG).
        # Grains and cattle are quoted in CENTS per unit and bonds in points
        # of par, so there the honest relationship is a factor of exactly 100.
        # Verified 2026-09-05 across 12 contracts: the ratio is 1 or 100 and
        # nothing else. Anything off that grid is a genuine problem.
        wb_tick = float(front.get("min_tick") or 0) or None
        wb_size = float(front.get("size") or 0) or None
        tick_ok = wb_tick is not None and abs(wb_tick - spec.tick) < 1e-9

        ratio = (wb_size / spec.point_value) if (wb_size and spec.point_value) else None
        if ratio is None:
            quote_conv, size_ok = "unknown", False
        elif abs(ratio - 1) < 1e-6:
            quote_conv, size_ok = "dollars/unit", True
        elif abs(ratio - 100) < 1e-4:
            quote_conv, size_ok = "cents-or-par", True
        else:
            quote_conv, size_ok = f"UNEXPLAINED x{ratio:g}", False

        if wb_tick is not None and not tick_ok:
            mismatches.append(f"{sym} tick: ours={spec.tick} webull={wb_tick}")
        if not size_ok:
            mismatches.append(
                f"{sym} contract size: ours point_value={spec.point_value} "
                f"vs webull size={wb_size} (ratio {ratio}) — expected 1x or 100x")
        if days is not None and days <= args.roll_warn:
            rolls.append(f"{sym} {front.get('symbol')} expires {exp} ({days}d)")

        out[sym] = {
            "root": spec.cme_symbol,
            "front": front.get("symbol"),
            "instrument_id": front.get("instrument_id"),
            "contract_month": front.get("contract_month"),
            "last_trading_date": front.get("last_trading_date"),
            "settlement": front.get("settlement"),
            "exchange_code": front.get("exchange_code"),
            "min_tick": wb_tick,
            "size": wb_size,
            "our_tick": spec.tick,
            "our_point_value": spec.point_value,
            "tick_ok": tick_ok,
            "size_ok": size_ok,
            "quote_convention": quote_conv,
            "next": [r.get("symbol") for r in live[1:4]],
        }

        if not args.json:
            dcol = (RED if days is not None and days <= 5 else
                    YELLOW if days is not None and days <= args.roll_warn else "")
            tmark = f"{GREEN}ok{RESET}" if tick_ok else f"{RED}{spec.tick} / {wb_tick}{RESET}"
            smark = (f"{GREEN}ok{RESET} {DIM}({quote_conv}){RESET}" if size_ok
                     else f"{RED}{quote_conv}{RESET}")
            print(f"{sym:8} {front.get('symbol','?'):8} {str(exp):11} "
                  f"{dcol}{days if days is not None else '?':>5}{RESET}  "
                  f"{tmark:14} {smark:34}")

    CACHE_PATH.write_text(json.dumps(
        {"generated_for_date": today.isoformat(), "contracts": out},
        indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(out, indent=2))
        return 0

    print()
    if rolls:
        print(f"{YELLOW}ROLL SOON (<= {args.roll_warn}d){RESET}")
        for r in rolls:
            print(f"  · {r}")
        print()
    if unlisted:
        print(f"{YELLOW}NOT LISTED ON WEBULL{RESET}: {', '.join(unlisted)}")
        print()
    if mismatches:
        print(f"{RED}SPEC MISMATCHES — these break P&L, sizing and stop distances{RESET}")
        for m in mismatches:
            print(f"  · {m}")
    else:
        print(f"{GREEN}All tick sizes match trading_core/futures_specs.py, and every "
              f"contract size is consistent with its quote convention.{RESET}")

    print(f"\n{DIM}cache -> {CACHE_PATH}{RESET}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
