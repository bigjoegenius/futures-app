#!/usr/bin/env python3
"""
webull_smoke.py — read-only handshake test for the Webull OpenAPI.

Milestone 1 of the Webull futures rollout. This script proves the whole
read path works — credentials, 2FA token, account, positions, futures
instruments, live quotes, historical bars — and it CANNOT place an order:
it never imports an order module and it asserts the order gate is closed
before it starts.

    python3 webull_smoke.py                 # full read-only handshake
    python3 webull_smoke.py --quick         # skip bars/depth, just auth+account
    python3 webull_smoke.py --symbols MES=F,MNQ=F
    python3 webull_smoke.py --verbose       # SDK debug logging to stderr

Every raw response is written to `webull_smoke_raw.json` next to this file.
That file is the point of the exercise as much as the PASS/FAIL table:
the Webull response *shapes* (field names, price types, bar ordering) are
not documented anywhere we can trust, and WebullFuturesBroker has to be
written against the real ones, not against a guess.

Exit code 0 = every non-skipped stage passed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trading_core import webull_api as wb  # noqa: E402

RAW_PATH = Path(__file__).resolve().parent / "webull_smoke_raw.json"
DEFAULT_SYMBOLS = ["MES=F", "MNQ=F", "ES=F", "NQ=F", "MGC=F"]

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
if not sys.stdout.isatty():
    GREEN = RED = YELLOW = DIM = RESET = ""

_raw: dict[str, object] = {}
_results: list[tuple[str, str, str]] = []      # (stage, status, detail)


def record(stage: str, status: str, detail: str = "") -> None:
    _results.append((stage, status, detail))
    colour = {"PASS": GREEN, "FAIL": RED, "SKIP": YELLOW, "WARN": YELLOW}.get(status, "")
    print(f"  {colour}{status:<4}{RESET}  {stage}" + (f"  {DIM}{detail}{RESET}" if detail else ""))


def stage(name: str):
    """Decorator-ish helper: run fn, catch everything, record the outcome."""
    def run(fn):
        print(f"\n{name}")
        try:
            return fn()
        except Exception as exc:                     # noqa: BLE001 — this is a probe
            record(name, "FAIL", f"{type(exc).__name__}: {exc}")
            if os.environ.get("WEBULL_SMOKE_TRACE") == "1":
                traceback.print_exc()
            return None
    return run


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS),
                    help="comma-separated yfinance-style symbols to probe")
    ap.add_argument("--quick", action="store_true",
                    help="auth + account only; skip market data")
    ap.add_argument("--verbose", action="store_true", help="SDK debug logging")
    ap.add_argument("--env-file", default=None, help="explicit .env path")
    args = ap.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]

    print("=" * 72)
    print("Webull OpenAPI — READ-ONLY handshake")
    print("=" * 72)

    # ── Hard safety gate ────────────────────────────────────────────────
    # This script must never be the thing that sends an order, even if the
    # environment is later configured to allow them.
    if wb.orders_enabled():
        print(f"{RED}REFUSING TO RUN{RESET}: WEBULL_ALLOW_ORDERS=1 is set. "
              "This is a read-only probe; unset it before running.")
        return 2
    record("order gate is closed", "PASS", "WEBULL_ALLOW_ORDERS != 1")

    # ── Stage 1: SDK present ────────────────────────────────────────────
    @stage("1. SDK import")
    def _sdk():
        import webull                                     # noqa: F401
        from webull.core.client import ApiClient          # noqa: F401
        from webull.data.common.category import Category
        from webull.data.common.timespan import Timespan
        try:
            import importlib.metadata as md
            ver = md.version("webull-openapi-python-sdk")
        except Exception:                                 # noqa: BLE001
            ver = "unknown"
        record("1. SDK import", "PASS", f"webull-openapi-python-sdk {ver}")
        assert Category.US_FUTURES.name == "US_FUTURES"
        record("1b. US_FUTURES category present", "PASS",
               f"id={Category.US_FUTURES.value[0]}")
        return Category, Timespan

    if _sdk is None:
        print(f"\n{RED}Cannot continue without the SDK.{RESET}\n"
              "    pip3 install --user --upgrade webull-openapi-python-sdk")
        return summarise()
    Category, Timespan = _sdk

    # ── Stage 2: credentials ────────────────────────────────────────────
    @stage("2. Credentials")
    def _creds():
        c = wb.load_credentials(env_file=args.env_file)
        record("2. Credentials", "PASS", c.redacted())
        return c

    if _creds is None:
        return summarise()
    creds = _creds

    # ── Stage 3: token state before we connect ──────────────────────────
    @stage("3. Existing token")
    def _tok():
        st = wb.token_status(creds.token_dir)
        _raw["token_status_before"] = st
        if not st["exists"]:
            record("3. Existing token", "WARN",
                   f"none at {st['path']} — expect a 2FA prompt in the Webull app")
        else:
            record("3. Existing token", "PASS",
                   f"status={st['status']} expires={st['expires']}")
        return st

    # ── Stage 4: TradeClient (this is where 2FA blocks) ─────────────────
    print(f"\n{DIM}Constructing clients. If this is the first run, Webull will "
          f"send a 2FA approval request — approve it in the Webull app within "
          f"5 minutes.{RESET}")

    @stage("4. TradeClient handshake")
    def _tc():
        t0 = time.time()
        tc = wb.make_trade_client(creds, unattended=False, verbose=args.verbose)
        record("4. TradeClient handshake", "PASS", f"{time.time() - t0:.1f}s")
        st = wb.token_status(creds.token_dir)
        _raw["token_status_after"] = st
        # An absent token file is only a problem when the app actually
        # requires the 2FA token flow. Ask the server which world we are in
        # rather than assuming.
        needs_token = wb.token_check_enabled(tc.api_client)
        _raw["token_check_enabled"] = needs_token
        if needs_token is False:
            record("4b. Access token", "PASS",
                   "2FA is OFF for this app -> no access token is issued; "
                   "nothing can expire out from under a daemon")
        elif st["exists"]:
            record("4b. Access token", "PASS",
                   f"status={st['status']} expires={st['expires']} path={st['path']}")
        else:
            record("4b. Access token", "FAIL",
                   f"2FA required (token_check_enabled={needs_token}) but no token "
                   f"was persisted at {st['path']}")
        return tc

    if _tc is None:
        return summarise()
    tc = _tc

    # ── Stage 5: accounts ───────────────────────────────────────────────
    account_id = creds.account_id

    @stage("5. Account list")
    def _accts():
        data = wb.unwrap(tc.account_v2.get_account_list())
        _raw["account_list"] = data
        record("5. Account list", "PASS", _shape(data))
        return data

    if _accts is not None:
        fut_id, all_accts = wb.pick_futures_account(_accts)
        listing = ", ".join(f"{a.get('account_class')}={a.get('account_id')}"
                            for a in all_accts) or "none"
        if fut_id:
            record("5b. FUTURES account selected", "PASS",
                   f"{fut_id}  [saw: {listing}]")
            if account_id and account_id != fut_id:
                record("5c. WEBULL_ACCOUNT_ID mismatch", "WARN",
                       f".env has {account_id} but the FUTURES account is {fut_id}")
            account_id = fut_id
        else:
            record("5b. FUTURES account selected", "FAIL",
                   f"no account_class=FUTURES in the list [saw: {listing}] — "
                   "futures may not be provisioned on this app/account yet")
            account_id = account_id or None

    if account_id:
        @stage("6. Account balance")
        def _bal():
            data = wb.unwrap(tc.account_v2.get_account_balance(account_id))
            _raw["account_balance"] = data
            record("6. Account balance", "PASS", _shape(data))

        @stage("7. Open positions")
        def _pos():
            data = wb.unwrap(tc.account_v2.get_account_position(account_id))
            _raw["account_positions"] = data
            record("7. Open positions", "PASS", _shape(data))

        @stage("8. Open orders (read-only)")
        def _open():
            data = wb.unwrap(tc.order_v3.get_order_open(account_id, page_size=10))
            _raw["open_orders"] = data
            record("8. Open orders (read-only)", "PASS", _shape(data))
    else:
        record("6-8. Account detail", "SKIP", "no account_id")

    if args.quick:
        return summarise()

    # ── Stage 9+: market data ───────────────────────────────────────────
    @stage("9. DataClient handshake")
    def _dc():
        dc = wb.make_data_client(creds, unattended=False, verbose=args.verbose)
        record("9. DataClient handshake", "PASS")
        return dc

    if _dc is None:
        return summarise()
    dc = _dc

    @stage("10. Futures products catalogue")
    def _prod():
        data = wb.unwrap(dc.instrument.get_futures_products(Category.US_FUTURES.name))
        _raw["futures_products"] = data
        record("10. Futures products catalogue", "PASS", _shape(data))
        return data

    # Resolve each of our roots to a live Webull contract. This is the
    # bridge that WebullFuturesBroker will depend on, so it is the single
    # most important thing to get a real response shape for.
    @stage("11. Contract resolution (root -> live contract)")
    def _instr():
        out = {}
        for sym in symbols:
            try:
                root = wb.to_root(sym)
                data = wb.unwrap(dc.instrument.get_futures_instrument(
                    code=root, category=Category.US_FUTURES.name))
                out[sym] = data
                record(f"11. {sym} -> code={root}", "PASS", _shape(data))
            except Exception as exc:                      # noqa: BLE001
                record(f"11. {sym}", "FAIL", f"{type(exc).__name__}: {exc}")
        _raw["instruments"] = out
        return out

    # 'MESmain' — the continuous contract. Cheapest possible quote probe and
    # the one that tells us whether futures market data is entitled at all.
    @stage("12. Snapshot quotes (continuous contracts)")
    def _snap():
        conts = [wb.continuous_symbol(s) for s in symbols]
        data = wb.unwrap(dc.futures_market_data.get_futures_snapshot(
            ",".join(conts), Category.US_FUTURES.name))
        _raw["snapshot"] = {"symbols": conts, "response": data}
        record("12. Snapshot quotes", "PASS", f"{','.join(conts)} -> {_shape(data)}")
        return data

    @stage("13. Historical bars (1m, continuous)")
    def _bars():
        cont = wb.continuous_symbol(symbols[0])
        data = wb.unwrap(dc.futures_market_data.get_futures_history_bars(
            cont, Category.US_FUTURES.name, Timespan.M1.name, count="50"))
        _raw["history_bars_m1"] = {"symbol": cont, "response": data}
        record("13. Historical bars (1m)", "PASS", f"{cont} -> {_shape(data)}")
        return data

    @stage("14. Order-book depth")
    def _depth():
        cont = wb.continuous_symbol(symbols[0])
        data = wb.unwrap(dc.futures_market_data.get_futures_depth(
            cont, Category.US_FUTURES.name, depth=5))
        _raw["depth"] = {"symbol": cont, "response": data}
        record("14. Order-book depth", "PASS", f"{cont} -> {_shape(data)}")

    return summarise()


def _shape(data: object, depth: int = 0) -> str:
    """One-line description of a JSON response, without dumping the payload."""
    if isinstance(data, dict):
        keys = list(data.keys())
        head = ",".join(keys[:6]) + ("…" if len(keys) > 6 else "")
        return f"dict[{len(keys)}]{{{head}}}"
    if isinstance(data, list):
        inner = _shape(data[0], depth + 1) if data and depth < 2 else ""
        return f"list[{len(data)}]" + (f" of {inner}" if inner else "")
    if data is None:
        return "null"
    s = str(data)
    return s[:60] + ("…" if len(s) > 60 else "")


def summarise() -> int:
    try:
        RAW_PATH.write_text(json.dumps(_raw, indent=2, default=str), encoding="utf-8")
    except OSError as exc:
        print(f"\n{YELLOW}could not write {RAW_PATH}: {exc}{RESET}")

    passed = sum(1 for _, s, _ in _results if s == "PASS")
    failed = sum(1 for _, s, _ in _results if s == "FAIL")
    warned = sum(1 for _, s, _ in _results if s in ("WARN", "SKIP"))

    print("\n" + "=" * 72)
    print(f"{GREEN}{passed} passed{RESET}  "
          f"{RED if failed else DIM}{failed} failed{RESET}  "
          f"{YELLOW if warned else DIM}{warned} warn/skip{RESET}")
    if failed:
        print("\nFailures:")
        for name, s, detail in _results:
            if s == "FAIL":
                first = detail.splitlines()[0] if detail else ""
                print(f"  {RED}·{RESET} {name}: {first}")
    print(f"\nRaw responses -> {RAW_PATH}")
    print("=" * 72)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
