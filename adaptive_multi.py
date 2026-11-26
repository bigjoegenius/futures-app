#!/usr/bin/env python3
"""
adaptive_multi.py — SIX per-market futures micro paper books in one daemon.

Each book: $10,000, ONE walk-forward-validated strategy, micros-only, DAILY bars,
fixed 1 micro per trade (the sizing that makes a $10k book actually fire — %-risk
sizing rounds to 0 micros on index futures, which is why the old books sat idle).

Per-market strategy + regime-gate decision (walk-forward OOS, 2026-06-08):
  adaptive_es  ES=F→MES  donchian_20   gate ON   OOS PF 2.49
  adaptive_nq  NQ=F→MNQ  ema_cross     gate ON   OOS PF 1.62
  adaptive_ym  YM=F→MYM  gap_fade      gate OFF  OOS PF 1.46   (fade fights a trend gate)
  adaptive_rty RTY=F→M2K ema_cross     gate ON   OOS PF 1.19   (low conviction)
  adaptive_gc  GC=F→MGC  donchian_55   gate ON   OOS PF 6.55   (rode the 2024-25 gold bull)
  adaptive_cl  CL=F→MCL  donchian_20   gate ON   OOS PF 2.67

Writes trades + equity_snapshots tagged book=adaptive_<mkt> (the public-viewer BOTs
cards read these) and a skipped_signals counterfactual log ("trades not taken" +
whether skipping was the right call). Deliverable emails are muted via
EMAIL_DELIVERABLES=0; only crash/self-heal alerts are sent.
"""
from __future__ import annotations
import os
import sys
import time
import json
import sqlite3
import smtplib
import traceback
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(BASE_DIR))   # /home/joe → trading_core live path
sys.path.insert(0, BASE_DIR)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass

from strategy_engine import StrategyEngine, DB_PATH, STRATEGIES, round_to_tick, Position  # noqa: E402
from market_analyzer import load_bars, score_strategies  # noqa: E402
from trading_core.broker import PaperBroker  # noqa: E402
from trading_core.risk import RiskRegulator, RiskLimits  # noqa: E402
from trading_core.futures_specs import MICRO_SPECS, micro_equivalent  # noqa: E402

ET = ZoneInfo("America/New_York")
LOG_PATH = os.path.join(BASE_DIR, "adaptive_multi.log")
START_EQ = 10_000.0
CYCLE_SEC = 1800                 # wake every 30 min; act only on a new completed daily bar
SNAPSHOT_INTERVAL_SEC = 3600     # one equity snapshot/hour/book (engine-throttled)
MAX_DD_PCT = 20.0                # Joe's choice: moderate drawdown halt
COUNTERFACTUAL_HORIZON_BARS = 20 # resolve a skipped signal over the next ~20 trading days

# ── Per-market validated config ────────────────────────────────────────────
BOOKS = [
    {"book": "adaptive_es",  "symbol": "ES=F",  "strategy": "donchian_20", "gate": True},
    {"book": "adaptive_nq",  "symbol": "NQ=F",  "strategy": "ema_cross",   "gate": True},
    {"book": "adaptive_ym",  "symbol": "YM=F",  "strategy": "gap_fade",    "gate": False},
    {"book": "adaptive_rty", "symbol": "RTY=F", "strategy": "ema_cross",   "gate": True},
    {"book": "adaptive_gc",  "symbol": "GC=F",  "strategy": "donchian_55", "gate": True},
    {"book": "adaptive_cl",  "symbol": "CL=F",  "strategy": "donchian_20", "gate": True},
]


def log(msg: str) -> None:
    line = f"[{datetime.now(ET):%Y-%m-%d %H:%M:%S ET}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── Failure email (kept ON — not a deliverable; bypasses EMAIL_DELIVERABLES) ──
def send_failure_email(subject: str, body: str) -> None:
    user = os.environ.get("GMAIL_USER", "")
    pw = os.environ.get("GMAIL_APP_PASSWORD", "")
    to = (os.environ.get("BALDWETCOBY_EMAIL_TO") or os.environ.get("GMAIL_USER")
          or "baldwetcoby@gmail.com")
    if not (user and pw and to):
        return
    try:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = user
        msg["To"] = to
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw)
            s.send_message(msg)
        log(f"failure email sent: {subject}")
    except Exception as e:
        log(f"failure email failed: {e}")


# ── Counterfactual ("trades not taken") store ───────────────────────────────
def ensure_skip_table() -> None:
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS skipped_signals (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                book            TEXT NOT NULL,
                signal_symbol   TEXT NOT NULL,
                micro_symbol    TEXT,
                strategy        TEXT NOT NULL,
                direction       TEXT,
                bar_date        TEXT NOT NULL,
                ts              TEXT NOT NULL,
                score           REAL,
                ref_price       REAL,
                intended_stop   REAL,
                intended_target REAL,
                reject_reason   TEXT,
                horizon_bars    INTEGER,
                outcome         TEXT DEFAULT 'pending',   -- win|loss|flat|pending
                outcome_ts      TEXT,
                bars_to_resolve INTEGER,
                hypothetical_pnl REAL,
                skip_was_correct INTEGER,                 -- 1 if skipping avoided a loss/flat
                UNIQUE(book, bar_date, strategy)
            )
        """)
        con.commit()
    finally:
        con.close()


def _bracket(strategy: str, direction: str, price: float, atr: float, tick: float):
    scfg = STRATEGIES.get(strategy, {})
    stop_mult = float(scfg.get("stop_atr_mult", 1.2))
    target_mult = float(scfg.get("target_atr_mult", 1.8))
    stop_dist = max(atr * stop_mult, tick * 8)
    target_dist = atr * target_mult if target_mult >= 1.0 else stop_dist * target_mult
    if direction == "long":
        return (round_to_tick(price - stop_dist, tick, -1), round_to_tick(price + target_dist, tick, 1))
    return (round_to_tick(price + stop_dist, tick, 1), round_to_tick(price - target_dist, tick, -1))


def log_skip(cfg, direction, bar_date, score, price, atr, reason, micro_sym, tick):
    stop, target = _bracket(cfg["strategy"], direction, price, atr, tick)
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.execute(
            "INSERT OR IGNORE INTO skipped_signals "
            "(book,signal_symbol,micro_symbol,strategy,direction,bar_date,ts,score,"
            " ref_price,intended_stop,intended_target,reject_reason,horizon_bars) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cfg["book"], cfg["symbol"], micro_sym, cfg["strategy"], direction,
             bar_date, datetime.now(timezone.utc).isoformat(), float(score),
             float(price), float(stop), float(target), reason, COUNTERFACTUAL_HORIZON_BARS),
        )
        con.commit()
    finally:
        con.close()


def resolve_skips(cfg, daily_df):
    """For this book's pending skips whose horizon has elapsed, replay forward
    daily bars to decide whether skipping was correct (avoided a loser/flat)."""
    micro_pv = MICRO_SPECS.get(micro_equivalent(cfg["symbol"]))
    pv = micro_pv.point_value if micro_pv else 1.0
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT * FROM skipped_signals WHERE book=? AND outcome='pending'",
            (cfg["book"],)).fetchall()
        dates = [str(x)[:10] for x in daily_df["datetime"]]
        for r in rows:
            bd = str(r["bar_date"])[:10]
            if bd not in dates:
                continue
            i = dates.index(bd)
            fut = daily_df.iloc[i + 1: i + 1 + r["horizon_bars"]]
            if len(fut) < r["horizon_bars"]:
                continue  # not enough forward bars yet → stay pending
            d = (r["direction"] or "").lower()
            stop, target = r["intended_stop"], r["intended_target"]
            outcome, bars = "flat", len(fut)
            for k in range(len(fut)):
                hi, lo = float(fut.iloc[k]["high"]), float(fut.iloc[k]["low"])
                if d == "long":
                    if lo <= stop:   outcome, bars = "loss", k + 1; break
                    if hi >= target: outcome, bars = "win", k + 1; break
                else:
                    if hi >= stop:   outcome, bars = "loss", k + 1; break
                    if lo <= target: outcome, bars = "win", k + 1; break
            if outcome == "win":
                pts = abs(target - r["ref_price"]); hypo = pts * pv - 2 * 2.62
            elif outcome == "loss":
                pts = abs(r["ref_price"] - stop); hypo = -(pts * pv) - 2 * 2.62
            else:
                last = float(fut.iloc[-1]["close"])
                pts = (last - r["ref_price"]) if d == "long" else (r["ref_price"] - last)
                hypo = pts * pv - 2 * 2.62
            con.execute(
                "UPDATE skipped_signals SET outcome=?,outcome_ts=?,bars_to_resolve=?,"
                "hypothetical_pnl=?,skip_was_correct=? WHERE id=?",
                (outcome, datetime.now(timezone.utc).isoformat(), bars, round(hypo, 2),
                 0 if outcome == "win" else 1, r["id"]))
        con.commit()
    finally:
        con.close()


# ── Open-position mirror into trade_log.json (the /portfolio drill-down reads this) ──
TRADE_LOG_JSON = os.path.join(BASE_DIR, "trade_log.json")


def save_open_positions(engine, book):
    try:
        existing = []
        if os.path.exists(TRADE_LOG_JSON):
            try:
                existing = json.loads(open(TRADE_LOG_JSON).read() or "[]")
            except Exception:
                existing = []
        kept = [t for t in existing if t.get("portfolio") != book]
        for p in engine.positions.values():
            kept.append({
                "portfolio": book, "symbol": p.symbol, "strategy": p.strategy,
                "direction": p.direction, "entry_time": p.entry_time,
                "entry_price": p.entry_price, "stop_price": p.stop_price,
                "target_price": p.target_price, "contracts": p.contracts,
                "status": "open",
            })
        with open(TRADE_LOG_JSON, "w") as f:
            json.dump(kept, f, indent=2)
    except Exception as e:
        log(f"[{book}] trade_log write failed: {e}")


# ── Engine construction ─────────────────────────────────────────────────────
def realized_pnl(book):
    """Sum of this book's CLOSED-trade P&L, so a restart resumes from the right
    equity instead of resetting to $10k (open positions re-enter at current
    price — a minor daily-bar discontinuity, acceptable for a shadow book)."""
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        r = con.execute(
            "SELECT COALESCE(SUM(pnl_dollars),0) FROM trades "
            "WHERE book=? AND status='closed'", (book,)).fetchone()
        return float(r[0] or 0.0)
    except Exception:
        return 0.0
    finally:
        con.close()


def make_engine(cfg):
    broker = PaperBroker(starting_equity=START_EQ, asset_class="futures",
                         allow_full_size_futures=False)
    risk = RiskRegulator(starting_equity=START_EQ, limits=RiskLimits(
        max_daily_loss_pct=5.0, max_drawdown_pct=MAX_DD_PCT,
        max_concurrent_positions=1, max_bucket_position_count=1,
        post_stop_cooldown_bars=1, post_target_cooldown_bars=0,
        strategy_loss_streak_limit=4, strategy_streak_cooldown_bars=3))
    return StrategyEngine(
        starting_balance=START_EQ, risk_mode="moderate",
        enabled_strategies=[cfg["strategy"]], broker=broker, risk=risk,
        guarded=True, portfolio_tag=cfg["book"], adaptive=True,
        regime_gate=cfg["gate"], fixed_contracts=1)


def completed_daily(symbol):
    """Daily bars with today's still-forming ET bar dropped (no repaint).
    load_bars returns a RangeIndex df with an ISO 'datetime' column."""
    df = load_bars(symbol, "1d", 400)
    if df is None or len(df) < 210 or "datetime" not in df.columns:
        return None
    today = datetime.now(ET).date().isoformat()
    mask = df["datetime"].astype(str).str[:10] < today
    df = df[mask].reset_index(drop=True)
    return df if len(df) >= 210 else None


def step_book(cfg, engine, last_bar_date):
    sym = cfg["symbol"]
    df = completed_daily(sym)
    if df is None:
        return last_bar_date
    bar_date = str(df["datetime"].iloc[-1])[:10]
    micro_sym = micro_equivalent(sym)
    tick = MICRO_SPECS[micro_sym].tick if micro_sym in MICRO_SPECS else 0.25

    # Resolve any now-mature counterfactuals each cycle (cheap).
    try:
        resolve_skips(cfg, df)
    except Exception as e:
        log(f"[{cfg['book']}] resolve_skips error: {e}")

    if bar_date == last_bar_date:
        return last_bar_date   # no new completed daily bar → only snapshot/manage below

    had_open = len(engine.positions) > 0
    engine._block_reasons.clear()
    engine.step(sym, df, timeframe="1d", live_price=None)
    opened = (len(engine.positions) > 0) and not had_open

    # Counterfactual: a real directional signal that scored but did NOT open.
    if not opened and len(engine.positions) == 0:
        try:
            scores = score_strategies(sym, df, tf="1d", strategy_filter=[cfg["strategy"]])
            info = scores.get(cfg["strategy"]) if isinstance(scores, dict) else None
            if info and info.get("direction", "NONE") != "NONE" and info.get("score", 0) >= 60:
                reason = (engine._block_reasons.get(f"{micro_sym}:{cfg['strategy']}")
                          or engine._block_reasons.get(f"{sym}:{cfg['strategy']}")
                          or "regime/gate or risk")
                price = float(df.iloc[-1]["close"])
                atr = float(info.get("signals", {}).get("atr") or 0) or \
                    float((df["high"] - df["low"]).tail(14).mean())
                log_skip(cfg, info["direction"].lower(), bar_date, info["score"],
                         price, atr, reason, micro_sym, tick)
                log(f"[{cfg['book']}] SKIP {info['direction']} {sym} @ {price:.2f} — {reason}")
        except Exception as e:
            log(f"[{cfg['book']}] skip-log error: {e}")

    if opened:
        p = list(engine.positions.values())[0]
        log(f"[{cfg['book']}] OPEN {p.direction} {p.symbol} x{p.contracts} @ "
            f"{p.entry_price:.2f} stop {p.stop_price:.2f} tgt {p.target_price:.2f}")
    return bar_date


def restore_open_positions(engines):
    """Rehydrate each book's open position from trade_log.json so a restart
    doesn't vaporize a multi-week daily-bar trade (every restart before
    2026-07-10 silently dropped them: make_engine() starts empty and
    save_open_positions() then erased the book's rows)."""
    try:
        saved = []
        if os.path.exists(TRADE_LOG_JSON):
            saved = json.loads(open(TRADE_LOG_JSON).read() or "[]")
    except Exception as e:
        log(f"position recovery: trade_log.json unreadable ({e}) — starting flat")
        return
    for c in BOOKS:
        eng = engines[c["book"]]
        for t in saved:
            if t.get("portfolio") != c["book"] or t.get("status") != "open":
                continue
            try:
                sym = str(t["symbol"])
                eng.positions[sym] = Position(
                    symbol=sym, strategy=str(t.get("strategy") or c["strategy"]),
                    direction=str(t["direction"]),
                    entry_price=float(t["entry_price"]),
                    stop_price=float(t["stop_price"]),
                    target_price=float(t["target_price"]),
                    contracts=float(t.get("contracts") or 1),
                    entry_time=str(t.get("entry_time") or ""),
                    atr_at_entry=float(t.get("atr_at_entry") or 0.0))
                if eng.risk is not None:
                    m = MICRO_SPECS.get(sym)
                    eng.risk.record_open(
                        symbol=sym,
                        notional=float(t["entry_price"])
                        * (m.point_value if m else 0.0)
                        * float(t.get("contracts") or 1))
                log(f"  • {c['book']}: recovered open {t['direction']} {sym} "
                    f"@ {float(t['entry_price']):.2f} "
                    f"(stop {float(t['stop_price']):.2f})")
            except Exception as e:
                log(f"  • {c['book']}: position recovery failed: {e}")


def main():
    log("=" * 60)
    log("Futures ADAPTIVE-MULTI starting — 6 per-market $10k micro books, "
        "fixed-1-micro, 20% DD halt (email→muted deliverables)")
    ensure_skip_table()
    engines = {c["book"]: make_engine(c) for c in BOOKS}
    restore_open_positions(engines)
    last_bar = {c["book"]: None for c in BOOKS}
    prev_open = {c["book"]: len(engines[c["book"]].positions) for c in BOOKS}
    for c in BOOKS:
        eng = engines[c["book"]]
        eng.balance = START_EQ + realized_pnl(c["book"])   # resume from real equity
        eng.on_trade_closed = (lambda b: lambda tr: log(
            f"[{b}] CLOSE {tr.direction} {tr.symbol} x{tr.contracts:g} @ "
            f"{tr.exit_price:.2f} ({tr.exit_reason}) P&L ${tr.pnl_dollars:+,.2f}"))(c["book"])
        log(f"  • {c['book']}: {c['symbol']}→{micro_equivalent(c['symbol'])} "
            f"{c['strategy']} regime_gate={c['gate']} resume_bal=${eng.balance:,.0f}")
        eng.record_equity_snapshot(min_interval_sec=0)     # refresh the card now

    while True:
        for c in BOOKS:
            eng = engines[c["book"]]
            try:
                last_bar[c["book"]] = step_book(c, eng, last_bar[c["book"]])
                # Snapshot on every open/close change (prompt card refresh);
                # otherwise hourly to keep the equity curve from getting noisy.
                cur_open = len(eng.positions)
                changed = cur_open != prev_open[c["book"]]
                eng.record_equity_snapshot(min_interval_sec=0 if changed else SNAPSHOT_INTERVAL_SEC)
                prev_open[c["book"]] = cur_open
                save_open_positions(eng, c["book"])
            except Exception as e:
                tb = traceback.format_exc()
                log(f"[{c['book']}] CYCLE ERROR: {e}\n{tb}")
                send_failure_email(f"[ADAPTIVE-MULTI] {c['book']} cycle error",
                                   f"{e}\n\n{tb}")
        time.sleep(CYCLE_SEC)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("adaptive-multi stopped (SIGINT)")
    except Exception as e:
        tb = traceback.format_exc()
        log(f"FATAL: {e}\n{tb}")
        send_failure_email("[ADAPTIVE-MULTI] FATAL — daemon crashed", f"{e}\n\n{tb}")
        raise
