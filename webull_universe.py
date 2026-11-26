#!/usr/bin/env python3
"""
webull_universe.py — build the tradeable Webull futures universe.

`get_futures_products()` returns 2,269 codes, the large majority of which are
obscure NYMEX energy swaps, basis contracts, weather indices and calendar
spreads that no discretionary or systematic retail book will ever touch.
This script resolves a curated candidate list of the MAJOR CME Group (plus
Coinbase Derivatives) products against the live instrument endpoint, so each
row carries the exchange's own tick size, contract size, front month and
expiry — not just a symbol.

Free: the instrument endpoint is not behind the market-data subscription.

    python3 webull_universe.py                  # resolve + table
    python3 webull_universe.py --json           # machine-readable
    python3 webull_universe.py --group metals   # one asset class
    python3 webull_universe.py --all-codes      # ALSO dump the raw 2,269-code catalogue

IMPORTANT LIMITATION: without the US_FUTURES market-data subscription there is
no volume or open-interest field, so nothing here can be ranked by liquidity.
"Listed" is not "liquid". Treat the thin end of each group with suspicion until
we can see real volume.

Read-only. Never places an order.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trading_core import webull_api as wb            # noqa: E402
from trading_core.futures_specs import ALL_SPECS     # noqa: E402

OUT_PATH = Path(__file__).resolve().parent / "webull_universe.json"

# Curated candidate roots. Anything that fails to resolve is dropped and
# reported, so an over-inclusive list here is harmless.
CANDIDATES: dict[str, list[str]] = {
    "equity_index": [
        "ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K",
        "EMD", "NKD", "MC",
    ],
    "metals": [
        "GC", "MGC", "SI", "SIL", "HG", "MHG", "PL", "PA", "ALI",
    ],
    "energy": [
        "CL", "MCL", "QM", "NG", "QG", "RB", "HO", "BZ",
    ],
    "fx": [
        "6E", "6J", "6B", "6A", "6C", "6S", "6M", "6N",
        "M6E", "M6A", "M6B", "M6C", "M6J", "M6S", "E7", "J7", "CNH",
    ],
    "rates": [
        "ZT", "ZF", "ZN", "ZB", "UB", "ZQ", "SR1", "SR3",
        "2YY", "5YY", "10Y", "30Y",
    ],
    "grains_softs": [
        "ZC", "ZS", "ZW", "KE", "ZM", "ZL", "ZO", "ZR",
    ],
    "livestock_dairy": [
        "HE", "LE", "GF", "DC", "CSC",
    ],
    "lumber_other": [
        "LBR", "H2O",
    ],
    "crypto": [
        "BTC", "MBT", "ETH", "MET", "SOL", "XRP", "ADA", "DOT", "LNK", "AVA", "DOG", "BCH", "LTC",
    ],
}

GREEN, RED, YELLOW, DIM, CYAN, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[36m", "\033[0m")
if not sys.stdout.isatty():
    GREEN = RED = YELLOW = DIM = CYAN = RESET = ""

# Roots we already carry specs for, so the table can show what is new.
SPECCED_ROOTS = {s.cme_symbol for s in ALL_SPECS.values()}


def _date(s) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def resolve(dc, root: str, retries: int = 2) -> list[dict]:
    """Listed MONTHLY contracts for a root, soonest expiry first."""
    for attempt in range(retries + 1):
        try:
            rows = wb.unwrap(dc.instrument.get_futures_instrument(
                code=root, category=wb.US_FUTURES))
            break
        except Exception as exc:                       # noqa: BLE001
            msg = str(exc)
            if "TOO_MANY_REQUESTS" in msg or "429" in msg:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    else:
        return []

    if isinstance(rows, dict):
        for key in ("data", "items", "instruments"):
            if isinstance(rows.get(key), list):
                rows = rows[key]
                break
    if not isinstance(rows, list):
        return []
    monthly = [r for r in rows if isinstance(r, dict)
               and str(r.get("contract_type", "MONTHLY")).upper() == "MONTHLY"]
    return sorted(monthly, key=lambda r: (_date(r.get("last_trading_date")) or dt.date.max))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--group", default=None, help="only this asset class")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all-codes", action="store_true",
                    help="also dump the full raw product catalogue")
    ap.add_argument("--delay", type=float, default=0.12,
                    help="seconds between instrument calls")
    args = ap.parse_args()

    today = dt.date.today()
    dc = wb.make_data_client(unattended=False)

    groups = ({args.group: CANDIDATES[args.group]} if args.group
              else CANDIDATES)

    universe: dict[str, list[dict]] = {}
    unlisted: dict[str, list[str]] = {}

    for group, roots in groups.items():
        rows_out, missing = [], []
        for root in roots:
            try:
                contracts = resolve(dc, root)
            except Exception as exc:                   # noqa: BLE001
                missing.append(f"{root} ({type(exc).__name__})")
                continue
            live = [c for c in contracts
                    if (_date(c.get("last_trading_date")) or dt.date.min) >= today]
            if not live:
                missing.append(root)
                continue
            front = live[0]
            exp = _date(front.get("last_trading_date"))
            rows_out.append({
                "root": root,
                "name": front.get("name"),
                "front": front.get("symbol"),
                "instrument_id": front.get("instrument_id"),
                "exchange": front.get("exchange_code"),
                "currency": front.get("currency"),
                "min_tick": front.get("min_tick"),
                "size": front.get("size"),
                "settlement": front.get("settlement"),
                "last_trading_date": front.get("last_trading_date"),
                "days_to_expiry": (exp - today).days if exp else None,
                "listed_contracts": len(live),
                "next_months": [c.get("symbol") for c in live[1:4]],
                "in_our_specs": root in SPECCED_ROOTS,
            })
            time.sleep(args.delay)
        universe[group] = rows_out
        if missing:
            unlisted[group] = missing

    payload = {"as_of": today.isoformat(), "groups": universe, "unresolved": unlisted}

    if args.all_codes:
        raw = wb.unwrap(dc.instrument.get_futures_products(wb.US_FUTURES))
        payload["full_catalogue"] = raw

    OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    total = sum(len(v) for v in universe.values())
    for group, rows in universe.items():
        if not rows:
            continue
        print(f"\n{CYAN}{group.replace('_', ' ').upper()}{RESET}  ({len(rows)})")
        print(f"  {'root':6} {'front':8} {'tick':>10} {'size':>12} {'exp':11} "
              f"{'d':>4} {'settle':6} {'ours':5} name")
        for r in sorted(rows, key=lambda x: x["root"]):
            mark = f"{GREEN}yes{RESET}" if r["in_our_specs"] else f"{DIM}new{RESET}"
            d = r["days_to_expiry"]
            dcol = RED if (d is not None and d <= 7) else (YELLOW if (d is not None and d <= 21) else "")
            print(f"  {r['root']:6} {str(r['front']):8} "
                  f"{_num(r['min_tick']):>10} {_num(r['size']):>12} "
                  f"{str(r['last_trading_date'])[:10]:11} "
                  f"{dcol}{d if d is not None else '?':>4}{RESET} "
                  f"{str(r['settlement'])[:6]:6} {mark:5} {str(r['name'])[:38]}")

    if unlisted:
        print(f"\n{YELLOW}NOT LISTED / UNRESOLVED{RESET}")
        for g, roots in unlisted.items():
            print(f"  {g}: {', '.join(roots)}")

    print(f"\n{total} tradeable products resolved. {DIM}-> {OUT_PATH}{RESET}")
    return 0


def _num(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{f:g}"


if __name__ == "__main__":
    sys.exit(main())
