#!/usr/bin/env python3
"""
run_autopilot.py — Headless daemon tying everything together for the futures book.

Responsibilities:
  1. Keep fresh data flowing (live_prices every 30s, fetch_data every 15 min)
  2. Run the paper StrategyEngine: step() every 5 minutes across all 18 symbols
  3. Run AutoPilot (Claude AI strategy selector) every hour
  4. Daily 4pm ET summary email + high-conviction (rolling top 5% confidence)
     per-trade alerts to baldwetcoby@gmail.com. No per-trade email on every
     open/close — only the top-percentile ones.
  5. Tail an autopilot_log.txt file for web_controller.py to display

Modes:
  python run_autopilot.py                           # AutoPilot portfolio (AI-gated)
  python run_autopilot.py --portfolio static_all    # Static portfolio (all strategies always on)
  python run_autopilot.py --dry-run                 # 60-sec self-check, then exit
"""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from email.mime.text import MIMEText

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

from futures_config import DB_PATH, FUTURES
from market_analyzer import load_bars, get_market_overview, generate_hourly_report_with_ai, STRATEGIES
from strategy_engine import StrategyEngine, TradeReport, CONTRACT_SPECS, DEFAULT_STRATEGIES, Position
from autopilot import AutoPilot
# Shared module lives at ~/trading/trading_core/ — one level above this app folder
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from trading_core.confidence_tracker import ConfidenceTracker
from trading_core.broker import PaperBroker, make_broker
from trading_core.risk import RiskRegulator, RiskLimits
from trading_core.futures_specs import MICRO_SPECS, micro_equivalent
import news_provider
import live_prices


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE_DIR, "autopilot_log.txt")
TRADE_LOG_JSON = os.path.join(BASE_DIR, "trade_log.json")
CONFIDENCE_WINDOW_JSON = os.path.join(BASE_DIR, "confidence_window.json")

STEP_INTERVAL_SEC       = 5 * 60
FETCH_INTERVAL_SEC      = 15 * 60
LIVE_POLL_INTERVAL_SEC  = 30
AUTOPILOT_INTERVAL_SEC  = 60 * 60
REPORT_HOUR_ET          = 16     # daily recap at 4pm ET

# Optional env-var allowlist: TRADE_SYMBOLS=ES=F,NQ=F limits both the
# autopilot and static engines to just those contracts. Unset = trade all.
_raw_allow = os.environ.get("TRADE_SYMBOLS", "").strip()
TRADE_SYMBOLS_ALLOWLIST: set[str] | None = (
    {s.strip() for s in _raw_allow.split(",") if s.strip()}
    if _raw_allow else None
)

# Rolling window of recent trade confidence scores. New trades whose
# confidence lands in the top (100 - HIGH_CONVICTION_PERCENTILE)% fire
# a special alert. Cold start (< HIGH_CONVICTION_MIN_SAMPLE values)
# falls back to HIGH_CONVICTION_COLD_CUTOFF so alerts can still fire
# right after deploy.
HIGH_CONVICTION_PERCENTILE  = 95.0
HIGH_CONVICTION_MIN_SAMPLE  = 50
HIGH_CONVICTION_COLD_CUTOFF = 85.0

_confidence_tracker = ConfidenceTracker(CONFIDENCE_WINDOW_JSON, max_size=200)


# ─── Logging ───────────────────────────────────────────────────────────
def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ─── Email ─────────────────────────────────────────────────────────────
def _email_recipient() -> str | None:
    # Futures-specific: baldwetcoby@gmail.com (user directive)
    return (os.environ.get("BALDWETCOBY_EMAIL_TO")
            or os.environ.get("FUTURES_EMAIL_TO")
            or "baldwetcoby@gmail.com")


def send_email(subject: str, body: str) -> None:
    if os.environ.get("EMAIL_DELIVERABLES", "1") == "0":
        log("deliverable email muted (EMAIL_DELIVERABLES=0)")
        return
    user = os.environ.get("GMAIL_USER")
    pw   = os.environ.get("GMAIL_APP_PASSWORD")
    to   = _email_recipient()
    if not (user and pw and to):
        log("(email not configured — skipping)")
        return
    try:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = user
        msg["To"] = to
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(user, pw)
            s.send_message(msg)
        log(f"email sent to {to}: {subject}")
    except Exception as e:
        log(f"email failed: {e}")


# ─── Trade log JSON persistence ────────────────────────────────────────
def _save_trade_log(engine: StrategyEngine, portfolio: str) -> None:
    try:
        existing = []
        if os.path.exists(TRADE_LOG_JSON):
            try:
                with open(TRADE_LOG_JSON) as f:
                    existing = json.loads(f.read() or "[]")
            except Exception:
                existing = []
        # Remove previous entries from this portfolio
        kept = [t for t in existing if t.get("portfolio") != portfolio]
        # Append open + closed from this engine
        for p in engine.positions.values():
            kept.append({
                "portfolio": portfolio,
                "symbol": p.symbol, "coin": p.symbol,
                "strategy": p.strategy, "direction": p.direction,
                "entry_time": p.entry_time, "entry_price": p.entry_price,
                "stop_price": p.stop_price, "target_price": p.target_price,
                "num_contracts": p.contracts, "contracts": p.contracts,
                "confidence": p.confidence,
                "confidence_source": p.confidence_source,
                "status": "open",
            })
        for t in engine.closed[-200:]:
            kept.append({
                "portfolio": portfolio,
                "symbol": t.symbol, "coin": t.symbol,
                "strategy": t.strategy, "direction": t.direction,
                "entry_time": t.entry_time, "entry_price": t.entry_price,
                "exit_time": t.exit_time, "exit_price": t.exit_price,
                "stop_price": t.stop_price, "target_price": t.target_price,
                "num_contracts": t.contracts, "contracts": t.contracts,
                "pnl_dollars": t.pnl_dollars, "pnl_pct": t.pnl_pct,
                "fees": t.fees, "exit_reason": t.exit_reason,
                "confidence": t.confidence,
                "confidence_source": t.confidence_source,
                "status": "closed",
            })
        with open(TRADE_LOG_JSON, "w") as f:
            json.dump(kept, f, indent=2)
    except Exception as e:
        log(f"trade_log.json write failed: {e}")


def _restore_open_positions(engine: StrategyEngine, portfolio: str) -> None:
    """Rehydrate this portfolio's open positions from trade_log.json so a
    restart doesn't vaporize them — the engine starts empty and the next
    _save_trade_log() would otherwise erase the still-open rows."""
    try:
        if not os.path.exists(TRADE_LOG_JSON):
            return
        with open(TRADE_LOG_JSON) as f:
            saved = json.loads(f.read() or "[]")
    except Exception as e:
        log(f"position recovery: trade_log.json unreadable ({e}) — starting flat")
        return
    for t in saved:
        if t.get("portfolio") != portfolio or t.get("status") != "open":
            continue
        try:
            sym = str(t["symbol"])
            engine.positions[sym] = Position(
                symbol=sym, strategy=str(t.get("strategy") or ""),
                direction=str(t.get("direction") or "long"),
                entry_price=float(t["entry_price"]),
                stop_price=float(t["stop_price"]),
                target_price=float(t["target_price"]),
                contracts=float(t.get("contracts") or t.get("num_contracts") or 1),
                entry_time=str(t.get("entry_time") or ""),
                atr_at_entry=float(t.get("atr_at_entry") or 0.0),
                confidence=t.get("confidence"),
                confidence_source=str(t.get("confidence_source") or ""))
            if engine.risk is not None:
                m = MICRO_SPECS.get(sym)
                pv = m.point_value if m else CONTRACT_SPECS.get(sym, {}).get("point_value", 0.0)
                engine.risk.record_open(
                    symbol=sym,
                    notional=float(t["entry_price"]) * pv
                    * float(t.get("contracts") or t.get("num_contracts") or 1))
            log(f"[{portfolio}] recovered open {t.get('direction')} {sym} @ "
                f"{float(t['entry_price']):.2f} (stop {float(t['stop_price']):.2f})")
        except Exception as e:
            log(f"[{portfolio}] position recovery failed: {e}")


# ─── Live price fetch ──────────────────────────────────────────────────
LIVE_PRICE_MAX_AGE_SEC = 5 * 60   # yfinance is 10-15min delayed; 5min is "fresh enough"

def fetch_live_price(symbol: str) -> float | None:
    """Return the most recent `last` from latest_prices for `symbol`, or None
    if the row is missing or older than LIVE_PRICE_MAX_AGE_SEC.

    The strategy engine falls back to the 1h bar close when None is returned,
    which is what it used to always do — so a stale feed degrades to the old
    behavior rather than opening trades on bad prices."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.execute("PRAGMA busy_timeout=2000")
        row = conn.execute(
            "SELECT last, updated_at FROM latest_prices WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        conn.close()
        if not row or row[0] is None:
            return None
        price, ts_str = float(row[0]), row[1]
        try:
            ts = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - ts).total_seconds()
            if age > LIVE_PRICE_MAX_AGE_SEC:
                return None
        except Exception:
            pass
        return price
    except Exception:
        return None


# ─── Workers ───────────────────────────────────────────────────────────
class LivePriceWorker(threading.Thread):
    def __init__(self, stop_event):
        super().__init__(daemon=True, name="live-prices")
        self.stop_event = stop_event
    def run(self):
        symbols = list(FUTURES.keys())
        conn = sqlite3.connect(DB_PATH)
        while not self.stop_event.is_set():
            try:
                live_prices.poll_once(symbols, conn, verbose=False)
            except Exception as e:
                log(f"live_prices error: {e}")
            for _ in range(LIVE_POLL_INTERVAL_SEC):
                if self.stop_event.is_set():
                    break
                time.sleep(1)
        conn.close()


class DataRefreshWorker(threading.Thread):
    def __init__(self, stop_event):
        super().__init__(daemon=True, name="data-refresh")
        self.stop_event = stop_event
    def run(self):
        time.sleep(5)
        while not self.stop_event.is_set():
            try:
                log("refreshing 1h + 1d candles...")
                subprocess.run([sys.executable, os.path.join(BASE_DIR, "fetch_data.py"), "--timeframe", "1h"],
                               check=False, cwd=BASE_DIR, capture_output=True, timeout=300)
                subprocess.run([sys.executable, os.path.join(BASE_DIR, "fetch_data.py")],
                               check=False, cwd=BASE_DIR, capture_output=True, timeout=300)
            except Exception as e:
                log(f"fetch_data error: {e}")
            for _ in range(FETCH_INTERVAL_SEC):
                if self.stop_event.is_set():
                    break
                time.sleep(1)


class StrategyWorker(threading.Thread):
    def __init__(self, engine, portfolio, stop_event):
        super().__init__(daemon=True, name=f"strategy-{portfolio}")
        self.engine = engine
        self.portfolio = portfolio
        self.stop_event = stop_event
        # Adaptive shadow book evaluates DAILY bars; all others use 1h.
        self.timeframe = "1d" if portfolio == "adaptive" else "1h"
    def run(self):
        time.sleep(10)
        while not self.stop_event.is_set():
            for sym in FUTURES.keys():
                if sym not in CONTRACT_SPECS:
                    continue
                if TRADE_SYMBOLS_ALLOWLIST is not None and sym not in TRADE_SYMBOLS_ALLOWLIST:
                    continue
                df = load_bars(sym, self.timeframe, 300)
                if df is None:
                    continue
                try:
                    live = fetch_live_price(sym)
                    self.engine.step(sym, df, timeframe=self.timeframe, live_price=live)
                except Exception as e:
                    log(f"[{self.portfolio}] strategy step {sym} error: {e}")
            _save_trade_log(self.engine, self.portfolio)
            # Hourly book equity snapshot — without this the BOTs day-P&L
            # for autopilot/static_all can never render (stale baseline).
            self.engine.record_equity_snapshot()
            for _ in range(STEP_INTERVAL_SEC):
                if self.stop_event.is_set():
                    break
                time.sleep(1)


class DailyReportWorker(threading.Thread):
    def __init__(self, engine, portfolio, stop_event):
        super().__init__(daemon=True, name="daily-report")
        self.engine = engine
        self.portfolio = portfolio
        self.stop_event = stop_event
        self._sent_date = None
    def run(self):
        # Standalone 4 PM futures recap is DISABLED by default. Its data
        # (balance, P&L, recent trades w/ confidence, by-symbol breakdown)
        # is now folded into the evening market brief at 15:30 ET — see
        # market-brief/evening_brief.py `_futures_autopilot_snapshot` and
        # `_render_futures_recap_html`. Set FUTURES_STANDALONE_RECAP=1 in
        # the env to re-enable this thread's email if you ever need it back.
        if os.environ.get("FUTURES_STANDALONE_RECAP", "0") != "1":
            log("futures standalone daily recap disabled "
                "(merged into evening brief). Set "
                "FUTURES_STANDALONE_RECAP=1 to re-enable.")
            return
        while not self.stop_event.is_set():
            try:
                now = datetime.now()
                if now.hour == REPORT_HOUR_ET and self._sent_date != now.date():
                    self._send_daily()
                    self._sent_date = now.date()
            except Exception as e:
                log(f"daily report error: {e}")
            for _ in range(60):
                if self.stop_event.is_set():
                    break
                time.sleep(1)
    def _send_daily(self):
        rep = self.engine.get_session_report()
        overview = get_market_overview()
        ai_summary = generate_hourly_report_with_ai(overview, self.engine.closed[-15:])
        tag = "[FUTURES DAILY]"
        subject = (f"{tag} {self.portfolio} — bal ${rep['balance']:,.0f} "
                   f"P&L {rep['total_pnl_pct']:+.2f}% ({rep['trades']} trades)")

        # Recent trades with confidence column
        recent_lines = []
        for t in self.engine.closed[-10:]:
            conf = f"{t.confidence:.0f}%" if t.confidence is not None else "—"
            recent_lines.append(
                f"  {t.symbol:<6} {t.direction.upper():<5} {t.strategy:<22} "
                f"pnl=${t.pnl_dollars:>+8.2f}  conf={conf}"
            )
        recent_block = "\n".join(recent_lines) if recent_lines else "  (no trades closed yet)"

        # Percentile snapshot
        p95 = _confidence_tracker.percentile(HIGH_CONVICTION_PERCENTILE)
        n = _confidence_tracker.sample_size()
        p95_str = f"{p95:.1f}" if p95 is not None else "—"
        body = (
            f"Futures {self.portfolio.upper()} Daily Summary — {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
            f"{'=' * 55}\n"
            f"Balance:        ${rep['balance']:,.2f}\n"
            f"Session P&L:    {rep['total_pnl_pct']:+.2f}%  (${rep['total_pnl']:+,.2f})\n"
            f"Trades:         {rep['trades']}  (win rate {rep['win_rate']:.1f}%)\n"
            f"Open positions: {rep['open_positions']}\n"
            f"Risk mode:      {rep['risk_mode']}\n"
            f"Strategies:     {', '.join(rep['enabled_strategies'][:10])}\n"
            f"Confidence window: {n} trades, {HIGH_CONVICTION_PERCENTILE:.0f}th pct = {p95_str}\n\n"
            f"Recent Trades\n{'-' * 55}\n{recent_block}\n\n"
            f"AI Market Report\n{'-' * 55}\n{ai_summary}\n"
        )
        send_email(subject, body)


# ─── High-conviction alert ─────────────────────────────────────────────
def _send_high_conviction_alert(portfolio: str, tr: TradeReport, reason: str) -> None:
    """Fire the special email for a top-percentile-confidence trade.

    Per user directive: baldwetcoby@gmail.com, tagged so it's obvious
    this is a rare event and filter-friendly in Gmail.
    """
    tag = "[FUTURES HIGH CONVICTION]"
    conf = tr.confidence if tr.confidence is not None else 0.0
    subject = (f"{tag} {tr.symbol} {tr.direction.upper()} @ {tr.entry_price:.4f} "
               f"— {conf:.0f}% confidence")
    body = (
        f"Futures {portfolio.upper()} — HIGH CONVICTION OPEN\n"
        f"{'=' * 55}\n"
        f"Symbol:      {tr.symbol}\n"
        f"Strategy:    {tr.strategy}\n"
        f"Direction:   {tr.direction.upper()}\n"
        f"Entry:       {tr.entry_price:.4f} at {tr.entry_time}\n"
        f"Contracts:   {tr.contracts}\n"
        f"Stop loss:   {tr.stop_price:.4f}\n"
        f"Take profit: {tr.target_price:.4f}\n"
        f"Confidence:  {conf:.1f}%  ({tr.confidence_source or 'n/a'})\n"
        f"Trigger:     {reason}\n"
    )
    send_email(subject, body)


# ─── Trade callbacks ───────────────────────────────────────────────────
def _make_callbacks(portfolio: str):
    def on_trade_opened(tr: TradeReport) -> None:
        conf_str = f"conf={tr.confidence:.1f}" if tr.confidence is not None else "conf=?"
        line = (f"OPENED  {tr.symbol}  {tr.strategy}  {tr.direction.upper()}  "
                f"entry={tr.entry_price:.4f}  stop={tr.stop_price:.4f}  target={tr.target_price:.4f}  "
                f"contracts={tr.contracts}  {conf_str}")
        log(f"[{portfolio}] {line}")
        # Only email when confidence is extreme (rolling top 5%).
        try:
            is_hc, reason = _confidence_tracker.is_top(
                tr.confidence,
                percentile=HIGH_CONVICTION_PERCENTILE,
                min_sample=HIGH_CONVICTION_MIN_SAMPLE,
                cold_cutoff=HIGH_CONVICTION_COLD_CUTOFF,
            )
            if is_hc:
                log(f"[{portfolio}] HIGH CONVICTION — {reason}")
                _send_high_conviction_alert(portfolio, tr, reason)
        except Exception as e:
            log(f"high-conviction check failed: {e}")

    def on_trade_closed(tr: TradeReport) -> None:
        ok = tr.pnl_dollars >= 0
        conf_str = f"conf={tr.confidence:.1f}" if tr.confidence is not None else "conf=?"
        line = (f"CLOSED  {tr.symbol}  {tr.strategy}  {tr.direction.upper()}  "
                f"pnl=${tr.pnl_dollars:+.2f} ({tr.pnl_pct:+.2f}%)  reason={tr.exit_reason}  {conf_str}")
        log(f"[{portfolio}] {line}")
        # Record the trade's confidence so the percentile window reflects
        # actual realized trades. No email — daily recap covers this.
        try:
            _confidence_tracker.record(tr.confidence)
        except Exception as e:
            log(f"confidence_tracker record failed: {e}")

    return on_trade_opened, on_trade_closed


# ─── Patch engine to also fire on_trade_opened ─────────────────────────
def _wire_engine_open_callback(engine: StrategyEngine, on_open):
    """StrategyEngine doesn't expose an on_open hook; wrap _open_position."""
    orig_open = engine._open_position
    def wrapped(symbol, strategy, direction, price, atr_val, ts, spec, *, raw_score: float = 0.0):
        orig_open(symbol, strategy, direction, price, atr_val, ts, spec, raw_score=raw_score)
        pos = engine.positions.get(symbol)
        if pos is not None:
            tr = TradeReport(
                symbol=pos.symbol, strategy=pos.strategy, direction=pos.direction,
                entry_time=pos.entry_time, entry_price=pos.entry_price,
                stop_price=pos.stop_price, target_price=pos.target_price,
                contracts=pos.contracts, status="open",
                confidence=pos.confidence,
                confidence_source=pos.confidence_source,
            )
            try:
                on_open(tr)
            except Exception as e:
                log(f"on_open callback error: {e}")
    engine._open_position = wrapped


# ─── Main ──────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Futures autopilot daemon")
    ap.add_argument("--balance", type=float, default=10_000.0)
    ap.add_argument("--risk", default="moderate", choices=["conservative", "moderate", "aggressive"])
    ap.add_argument("--portfolio", default="autopilot",
                    choices=["autopilot", "static_all", "adaptive"],
                    help="autopilot = Claude-gated strategies; static_all = all strategies always on; "
                         "adaptive = daily regime/direction-gated trend whitelist (shadow book)")
    ap.add_argument("--ai-interval", type=int, default=AUTOPILOT_INTERVAL_SEC)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    from db_setup import create_database
    create_database()

    if TRADE_SYMBOLS_ALLOWLIST is not None:
        log(f"TRADE_SYMBOLS allowlist active — only trading: "
            f"{sorted(TRADE_SYMBOLS_ALLOWLIST)}")
    else:
        log("TRADE_SYMBOLS unset — trading all configured futures")

    # Seed the rolling confidence window from any prior closed trades on
    # this box so the top-5% gate doesn't start completely empty after
    # a restart. Only runs when the window itself is empty on disk.
    try:
        if _confidence_tracker.sample_size() == 0:
            conn = sqlite3.connect(DB_PATH)
            conn.execute("PRAGMA busy_timeout=2000")
            try:
                rows = conn.execute(
                    "SELECT confidence FROM trades "
                    "WHERE confidence IS NOT NULL AND status='closed' "
                    "ORDER BY id DESC LIMIT 200"
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            conn.close()
            seeded = 0
            for (c,) in rows:
                if c is not None:
                    _confidence_tracker.record(c)
                    seeded += 1
            if seeded:
                log(f"confidence window seeded with {seeded} historical trades")
    except Exception as e:
        log(f"confidence seed failed: {e}")

    on_open, on_close = _make_callbacks(args.portfolio)

    # Static / AutoPilot start from all strategies; the adaptive shadow book
    # trades only the validated daily trend whitelist (per-market proven).
    ADAPTIVE_WHITELIST = ["ema_cross", "donchian_20", "donchian_55",
                          "liquidity_sweep_reclaim", "macd_momentum"]
    if args.portfolio == "adaptive":
        initial_enabled = list(ADAPTIVE_WHITELIST)
    else:
        initial_enabled = list(DEFAULT_STRATEGIES)

    # ── Guarded mode for the autopilot portfolio ──
    # The autopilot routes every trade through a Schwab-realistic PaperBroker
    # (micros only, integer contracts, session-aware slippage, margin checks)
    # and clears a RiskRegulator (daily-loss / drawdown / correlation /
    # cooldown) before opening. The static_all portfolio stays unguarded so
    # it keeps collecting data on every strategy regardless of profitability,
    # per Joe's data-collection mandate.
    broker = None
    risk = None
    if args.portfolio == "autopilot":
        broker = PaperBroker(
            starting_equity=args.balance, asset_class="futures",
            allow_full_size_futures=False,  # $10k can only hold micros overnight
        )
        risk = RiskRegulator(
            starting_equity=args.balance,
            limits=RiskLimits(
                max_daily_loss_pct=5.0,      # halt new entries at -5% intraday
                max_drawdown_pct=12.0,        # halt at -12% peak-to-trough
                max_concurrent_positions=3,   # $10k caps practical exposure
                max_bucket_position_count=1,  # no ES+NQ+YM stacking
                post_stop_cooldown_bars=8,    # 8 hours after a stop on 1h bars
                post_target_cooldown_bars=2,
                strategy_loss_streak_limit=3,
                strategy_streak_cooldown_bars=24,
            ),
        )
        log(f"GUARDED mode: micros-only, regulator active, "
            f"5%/day + 12% drawdown halts, 1 position per correlation bucket")
    elif args.portfolio == "adaptive":
        broker = PaperBroker(
            starting_equity=args.balance, asset_class="futures",
            allow_full_size_futures=False,
        )
        risk = RiskRegulator(
            starting_equity=args.balance,
            limits=RiskLimits(
                max_daily_loss_pct=5.0,
                max_drawdown_pct=12.0,
                max_concurrent_positions=4,
                max_bucket_position_count=1,
                post_stop_cooldown_bars=1,    # DAILY bars — keep it tradeable
                post_target_cooldown_bars=0,
                strategy_loss_streak_limit=4,
                strategy_streak_cooldown_bars=3,
            ),
        )
        log("ADAPTIVE shadow book: daily timeframe + EMA50/200 regime/direction "
            "gate + trend whitelist; micros-only guarded")
    else:
        log(f"STATIC mode (unguarded): all {len(initial_enabled)} strategies "
            f"always on, fractional contracts allowed for data collection only")

    engine = StrategyEngine(
        starting_balance=args.balance,
        risk_mode=args.risk,
        enabled_strategies=initial_enabled,
        on_trade_closed=on_close,
        broker=broker,
        risk=risk,
        guarded=(args.portfolio in ("autopilot", "adaptive")),
        portfolio_tag=args.portfolio,
        adaptive=(args.portfolio == "adaptive"),
    )
    _wire_engine_open_callback(engine, on_open)
    _restore_open_positions(engine, args.portfolio)

    stop_event = threading.Event()

    log("=" * 55)
    log(f"Futures {args.portfolio.upper()} starting  "
        f"(balance=${args.balance:,.0f}, risk={args.risk}, "
        f"strategies={len(initial_enabled)}, email→{_email_recipient()})")
    log("=" * 55)

    workers = [
        LivePriceWorker(stop_event),
        DataRefreshWorker(stop_event),
        StrategyWorker(engine, args.portfolio, stop_event),
        DailyReportWorker(engine, args.portfolio, stop_event),
    ]
    for w in workers:
        w.start()

    pilot = None
    if args.portfolio == "autopilot":
        pilot = AutoPilot(
            engine,
            interval_seconds=args.ai_interval,
            on_status_update=lambda d: log(
                f"autopilot decision: risk={d.get('risk_mode')} "
                f"n_enabled={len(d.get('enabled', []))} "
                f"conf={d.get('overall_confidence','?')}% "
                f"source={d.get('source')}"
            ),
        )
        try:
            pilot.run_once()
        except Exception as e:
            log(f"initial autopilot error: {e}")
        pilot.start()

    try:
        if args.dry_run:
            log("dry-run: will exit in 60s")
            time.sleep(60)
        else:
            while True:
                time.sleep(30)
                # Periodic news sniff
                try:
                    pre = news_provider.get_pretrade_check() if hasattr(news_provider, "get_pretrade_check") else None
                    if pre and pre.get("summary"):
                        log(f"news: {pre['summary'][:200]}")
                except Exception:
                    pass
    except KeyboardInterrupt:
        log("shutdown requested")
    finally:
        log("stopping workers...")
        stop_event.set()
        if pilot:
            pilot.stop()
        _save_trade_log(engine, args.portfolio)
        rep = engine.get_session_report()
        log(f"final [{args.portfolio}]: balance=${rep['balance']:,.2f}  "
            f"trades={rep['trades']}  win={rep['win_rate']:.1f}%")


if __name__ == "__main__":
    main()
