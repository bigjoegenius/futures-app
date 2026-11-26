#!/usr/bin/env python3
"""
strategy_engine.py — Paper-trading engine for the futures app.

What it does:
  - You call engine.step(symbol, df) every bar (or on a schedule).
  - It checks each enabled strategy for an entry signal.
  - It opens / manages / closes paper positions with stops + targets.
  - Closed trades get written to the `trades` table and also appended to
    trade_log.json (mirrors crypto-app's format).

Risk sizing:
  - Each trade risks a fixed % of account equity based on risk_mode:
      conservative = 0.5%, moderate = 1%, aggressive = 2%
  - Position size is computed from (risk_dollars / distance_to_stop_per_contract).
  - Stop is an ATR-based distance; target is 1.8x ATR by default (1R:1.8R).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from typing import Callable, Optional

import numpy as np
import pandas as pd

from futures_config import DB_PATH, FUTURES
from market_analyzer import score_strategies, load_bars, atr, STRATEGIES

# Shared trading_core (one level up). When None broker/regulator are passed
# the engine falls back to its legacy direct-fill behavior (used by the
# static data-collection worker). When they're passed (the autopilot path),
# every entry routes through the Schwab-realistic PaperBroker and clears
# the RiskRegulator before it opens.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from trading_core.broker import (
    Broker, Order, Quote, Fill, PaperBroker, round_qty_futures, round_to_tick,
)
from trading_core.risk import RiskRegulator
from trading_core.sessions import (
    strategy_allowed_now, is_near_expiry, session_slippage_multiplier,
)
from trading_core.futures_specs import (
    get_spec as get_micro_or_full_spec, MICRO_SPECS, FULL_SPECS,
    micro_equivalent, is_micro as is_micro_sym,
)
from trading_core.walkforward_gate import WalkforwardGate


TRADE_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trade_log.json")

# Strategies whose backtest expectancy is *negative* and which should never
# fire in the live autopilot path. The static-all worker still runs them
# for ongoing data collection (per Joe's mandate: keep collecting data on
# every strategy on adamserver).
LIVE_BLOCKED_STRATEGIES: set[str] = {
    # Triple confluence is structurally too rare and too late on futures.
    # The crypto-app version had -$1,345 net P&L; the futures-app port
    # inherits the same fragility on a smaller sample.
    "triple_confluence",
}

# Per-symbol live-blocked strategies (autopilot only).
# macd_momentum on ES daily: 145 trades, 39.3% WR, -$4,094 net, max DD 65%.
# Keep collecting data on it, but don't trade it live.
LIVE_BLOCKED_PER_SYMBOL: dict[str, set[str]] = {
    "ES=F":  {"macd_momentum"},
    "MES=F": {"macd_momentum"},
}


# ─── Contract specs (point value, tick) ─────────────────────────────────
# Approximations — these are the standard CME front-month point values.
CONTRACT_SPECS: dict[str, dict] = {
    # Equity indexes
    "ES=F":  {"name": "E-mini S&P 500",    "point_value": 50.0,  "tick": 0.25},
    "NQ=F":  {"name": "E-mini Nasdaq 100", "point_value": 20.0,  "tick": 0.25},
    "YM=F":  {"name": "E-mini Dow",        "point_value": 5.0,   "tick": 1.0},
    "RTY=F": {"name": "E-mini Russell",    "point_value": 50.0,  "tick": 0.10},
    # Energy
    "CL=F":  {"name": "WTI Crude Oil",     "point_value": 1000.0, "tick": 0.01},
    "NG=F":  {"name": "Natural Gas",       "point_value": 10000.0, "tick": 0.001},
    # Metals
    "GC=F":  {"name": "Gold",              "point_value": 100.0, "tick": 0.10},
    "SI=F":  {"name": "Silver",            "point_value": 5000.0, "tick": 0.005},
    "HG=F":  {"name": "Copper",            "point_value": 25000.0, "tick": 0.0005},
    # Bonds
    "ZB=F":  {"name": "30Y T-Bond",        "point_value": 1000.0, "tick": 1/32},
    "ZN=F":  {"name": "10Y T-Note",        "point_value": 1000.0, "tick": 1/64},
    # Ags
    "ZC=F":  {"name": "Corn",              "point_value": 50.0,  "tick": 0.25},
    "ZS=F":  {"name": "Soybeans",          "point_value": 50.0,  "tick": 0.25},
    "ZW=F":  {"name": "Wheat",             "point_value": 50.0,  "tick": 0.25},
    "KC=F":  {"name": "Coffee",            "point_value": 375.0, "tick": 0.05},
    "SB=F":  {"name": "Sugar",             "point_value": 1120.0, "tick": 0.01},
    "CT=F":  {"name": "Cotton",            "point_value": 500.0, "tick": 0.01},
    "LE=F":  {"name": "Live Cattle",       "point_value": 400.0, "tick": 0.025},
}

# Generic per-side commission + slippage estimate for paper trading
FEE_PER_CONTRACT_PER_SIDE = 2.50   # $ per contract, per open or close
SLIPPAGE_TICKS            = 1       # extra ticks against you on fill

RISK_MODES = {"conservative": 0.005, "moderate": 0.01, "aggressive": 0.02}
# All 28 strategies from market_analyzer.STRATEGIES catalog
DEFAULT_STRATEGIES = list(STRATEGIES.keys())


@dataclass
class TradeReport:
    symbol: str
    strategy: str
    direction: str              # "long" | "short"
    entry_time: str
    entry_price: float
    exit_time: Optional[str] = None
    exit_price: Optional[float] = None
    stop_price: float = 0.0
    target_price: float = 0.0
    contracts: float = 0.0
    pnl_dollars: float = 0.0
    pnl_pct: float = 0.0
    fees: float = 0.0
    exit_reason: Optional[str] = None
    status: str = "open"
    # 0-100 probability this trade hits TP before SL, derived from the raw
    # strategy score. Populated at open; preserved through close.
    confidence: Optional[float] = None
    confidence_source: str = ""


@dataclass
class Position:
    symbol: str
    strategy: str
    direction: str
    entry_price: float
    stop_price: float
    target_price: float
    contracts: float
    entry_time: str
    atr_at_entry: float
    confidence: Optional[float] = None
    confidence_source: str = ""
    # [2026-09-06 F1] Highest/lowest price seen AFTER the fill while the entry
    # bar is still forming. Same-bar exit checks read these instead of the
    # bar's own high/low, which include ticks from before the position existed.
    post_entry_high: Optional[float] = None
    post_entry_low: Optional[float] = None


class StrategyEngine:
    def __init__(
        self,
        starting_balance: float = 10_000.0,
        risk_mode: str = "moderate",
        enabled_strategies: list[str] | None = None,
        on_trade_closed: Callable[[TradeReport], None] | None = None,
        *,
        broker: Broker | None = None,
        risk: RiskRegulator | None = None,
        guarded: bool = False,
        portfolio_tag: str = "static",
        adaptive: bool = False,
        fixed_contracts: int | None = None,
        regime_gate: bool | None = None,
    ):
        self.balance = float(starting_balance)
        self.starting_balance = float(starting_balance)
        self.risk_mode = risk_mode if risk_mode in RISK_MODES else "moderate"
        self.enabled: set[str] = set(enabled_strategies or DEFAULT_STRATEGIES)
        self.positions: dict[str, Position] = {}   # one position per symbol
        self.closed: list[TradeReport] = []
        self.on_trade_closed = on_trade_closed
        self.min_score_to_enter = 60.0
        self._last_entry_bar: dict[str, str] = {}

        # ── New guarded path (autopilot only). Static-all worker leaves
        # broker/risk None so it keeps collecting trade data on every
        # strategy without margin / regulator gates getting in the way.
        self.broker = broker
        self.risk = risk
        self.guarded = bool(guarded or (broker is not None and risk is not None))
        self.portfolio_tag = portfolio_tag
        # Adaptive (shadow) book: daily timeframe (skips intraday session gating).
        self.adaptive = bool(adaptive)
        # EMA50/200 regime/direction gate. Decoupled from `adaptive` so a daily
        # book can skip session gating WITHOUT forcing the regime filter on
        # (e.g. a mean-reversion/fade book wants no trend gate). Defaults to
        # `adaptive` for backward compatibility with the single adaptive book.
        self._regime_gate = self.adaptive if regime_gate is None else bool(regime_gate)
        # Fixed-size override (adaptive_multi micro books): when set, the guarded
        # path trades EXACTLY this many integer contracts per signal instead of
        # %-risk sizing. This is what makes a $10k micro book actually trade —
        # %-risk + a daily-ATR stop rounds to 0 micros (the idle-book bug).
        self.fixed_contracts = int(fixed_contracts) if fixed_contracts else None
        self._block_reasons: dict[str, str] = {}  # diagnostics for the controller
        # Walk-forward gate (~/trading/walkforward_gate.json). Permissive
        # when the file is absent so static engines never get held up.
        self._wf_gate = WalkforwardGate() if self.guarded else None

    # ── Config ─────────────────────────────────────────────────────────
    def set_risk(self, mode: str) -> None:
        if mode in RISK_MODES:
            self.risk_mode = mode

    def enable(self, strategy: str) -> None:
        self.enabled.add(strategy)

    def disable(self, strategy: str) -> None:
        self.enabled.discard(strategy)

    def _regime_allows(self, df, direction: str) -> bool:
        """Adaptive book: long only in an uptrend, short only in a downtrend
        (daily EMA50 vs EMA200). Stays flat with <200 bars or on any error."""
        try:
            close = df["close"]
            if len(close) < 200:
                return False
            ema50 = close.ewm(span=50, adjust=False).mean().iloc[-1]
            ema200 = close.ewm(span=200, adjust=False).mean().iloc[-1]
        except Exception:
            return False
        uptrend = ema50 > ema200
        return (direction == "long" and uptrend) or (direction == "short" and not uptrend)

    # ── Core loop ──────────────────────────────────────────────────────
    def step(self, symbol: str, df: pd.DataFrame, timeframe: str = "1h",
             live_price: Optional[float] = None) -> None:
        """Run one tick of the engine for one symbol.

        Guarded mode (autopilot): every entry must clear the RiskRegulator,
        the session gate, the expiry gate, and the live-blocked strategy
        list before broker.submit() fills.

        Unguarded mode (static-all worker): legacy behavior. Used for the
        ongoing data-collection portfolio that runs every strategy on every
        bar regardless of profitability.

        `live_price`, when provided, is used as the fill price for new market
        entries and widens the high/low envelope for stop/target checks so
        they can trigger mid-bar. Leave it None for backtests (walk-forward
        replay must use only closed-bar data).
        """
        if df is None or len(df) < 60:
            return
        spec = CONTRACT_SPECS.get(symbol)
        if not spec:
            return

        bar_close = float(df["close"].iloc[-1])
        bar_high = float(df["high"].iloc[-1])
        bar_low = float(df["low"].iloc[-1])
        lp = float(live_price) if live_price is not None else None
        # For market entries, fill at the live tick when it's available;
        # otherwise fall back to the last bar's close (legacy behavior).
        last = lp if lp is not None else bar_close
        # Widen the bar envelope with the live tick so stops/targets can
        # trigger between bar boundaries.
        high = max(bar_high, lp) if lp is not None else bar_high
        low = min(bar_low, lp) if lp is not None else bar_low
        now = df["datetime"].iloc[-1].isoformat() if "datetime" in df else datetime.now(timezone.utc).isoformat()
        now_dt = self._parse_ts(now)

        # One entry per bar per symbol — without this, a 5-min step loop over
        # 1h bars re-opens identical trades when the bar already bracketed the target.
        is_new_bar = self._last_entry_bar.get(symbol) != now

        pos = self.positions.get(symbol)
        pos_key, pos_spec = symbol, spec
        if pos is None and self.guarded:
            # Guarded mode stores positions under the EXECUTING (micro)
            # symbol while step() receives the full signal symbol, so the
            # exit path must also look up the micro key — and manage with
            # the micro's spec so exits book P&L at the micro point value.
            exec_sym = self._trade_symbol(symbol)
            if exec_sym != symbol:
                pos = self.positions.get(exec_sym)
                if pos is not None:
                    pos_key = exec_sym
                    m = MICRO_SPECS.get(exec_sym)
                    if m is not None:
                        pos_spec = {"name": m.name,
                                    "point_value": m.point_value,
                                    "tick": m.tick}
        if pos is not None:
            # Check EVERY bar from entry onward, not just the latest. Without
            # this, a position whose TP/SL was hit on any bar other than the
            # current one gets stuck open forever (2026-04-22 phantom-open bug).
            self._sweep_manage_position(pos, df, pos_spec)
            if pos_key not in self.positions:
                pass  # was closed during sweep
            else:
                # Fallback to last-bar check in case sweep couldn't resolve
                # (e.g. entry_time not found in df)
                if pos.entry_time == now:
                    # [2026-09-06 F1] The position opened on this still-forming
                    # bar, whose high/low also cover the minutes BEFORE the
                    # fill — a pre-entry wick would fake a stop/target hit.
                    # Judge the entry bar on post-entry ticks only.
                    px = lp if lp is not None else bar_close
                    prev_h, prev_l = pos.post_entry_high, pos.post_entry_low
                    pos.post_entry_high = max(
                        px, prev_h if prev_h is not None else pos.entry_price)
                    pos.post_entry_low = min(
                        px, prev_l if prev_l is not None else pos.entry_price)
                    if (pos.post_entry_high, pos.post_entry_low) != (prev_h, prev_l):
                        self._persist_open_position(pos, pos_spec)
                    self._manage_position(pos, pos.post_entry_high,
                                          pos.post_entry_low, px, now, pos_spec)
                else:
                    self._manage_position(pos, high, low, last, now, pos_spec)
                if pos_key in self.positions:
                    return

        if not is_new_bar:
            return
        self._last_entry_bar[symbol] = now

        # ── Signal evaluation: lookahead-bias fix ──
        # When a live_price is available, the latest df row is mid-formation.
        # Score against bar i-1 (the last *closed* bar) so signals don't see
        # data the live market hasn't printed yet.
        if lp is not None and len(df) >= 61:
            signal_df = df.iloc[:-1]
        else:
            signal_df = df

        scores = score_strategies(symbol, signal_df, tf=timeframe, strategy_filter=self.enabled)
        candidates = []
        for sid, info in scores.items():
            if sid not in self.enabled:
                continue
            if info["direction"] == "NONE":
                continue
            if info["score"] < self.min_score_to_enter:
                continue
            candidates.append((sid, info))

        if not candidates:
            return

        candidates.sort(key=lambda kv: kv[1]["score"], reverse=True)

        # In guarded mode, walk candidates in score order and take the first
        # one that clears all gates. Unguarded mode takes the top candidate.
        for sid, info in candidates:
            direction = info["direction"].lower()
            # Adaptive (shadow) book: trade only with the daily regime —
            # longs in an uptrend, shorts in a downtrend (EMA50 vs EMA200).
            if self._regime_gate and not self._regime_allows(signal_df, direction):
                self._block_reasons[f"{symbol}:{sid}"] = "adaptive regime/direction gate"
                continue
            # Resolve the EXECUTING symbol up front (full → micro in guarded
            # mode) so every gate evaluates against what actually trades.
            exec_symbol = self._trade_symbol(symbol)
            if self.guarded:
                ok, why = self._guarded_entry_allowed(
                    exec_symbol, sid, direction, now_dt)
                if not ok:
                    self._block_reasons[f"{exec_symbol}:{sid}"] = why
                    continue
            atr_val = float(info["signals"].get("atr",
                            max(last * 0.01, spec["tick"] * 4)))
            raw_score = float(info.get("score", 0.0))
            # Swap spec to the executing symbol's so point_value / tick are
            # correct for the actual contract being filled.
            exec_spec = spec
            if exec_symbol != symbol:
                m = MICRO_SPECS.get(exec_symbol)
                if m is not None:
                    exec_spec = {
                        "name": m.name, "point_value": m.point_value,
                        "tick": m.tick,
                    }
            self._open_position(exec_symbol, sid, direction, last, atr_val,
                                now, exec_spec, raw_score=raw_score)
            break

    @staticmethod
    def _parse_ts(ts: str) -> datetime:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return datetime.now(timezone.utc)

    def _trade_symbol(self, signal_symbol: str) -> str:
        """In guarded (micros-only) mode the autopilot evaluates strategies
        on full-size symbols (ES=F, NQ=F — where yfinance has 6+ years of
        history) but EXECUTES on the micro equivalent (MES=F, MNQ=F) so the
        $10k account can survive overnight. The micro tracks the full-size
        1:1 in price; only the point value (and therefore the margin and
        PnL math) differs.

        Static (unguarded) mode trades the symbol as given — no translation.
        """
        if not self.guarded:
            return signal_symbol
        if is_micro_sym(signal_symbol):
            return signal_symbol
        eq = micro_equivalent(signal_symbol)
        return eq or signal_symbol

    def _guarded_entry_allowed(self, symbol: str, strategy: str,
                                direction: str, ts: datetime) -> tuple[bool, str]:
        """Run a candidate through every gate. Returns (allowed, reason).

        Note: `symbol` here is the SIGNAL symbol (ES=F). Gates evaluate
        against the symbol that will actually trade (MES=F when guarded),
        because correlation buckets, walk-forward approval, and the
        per-symbol cooldown all key off the executing symbol.

        Order of cheap-checks-first:
          1. Live-blocked strategy list (free)
          2. Session gating (free)
          3. Expiry gating (free)
          4. Walk-forward gate (cheap)
          5. Risk regulator (cheap)
          6. Broker buying-power (touched by submit())
        """
        # 1. Permanent live-block list
        if strategy in LIVE_BLOCKED_STRATEGIES:
            return False, f"strategy '{strategy}' is permanently live-blocked"
        sym_blocked = LIVE_BLOCKED_PER_SYMBOL.get(symbol, set())
        if strategy in sym_blocked:
            return False, f"strategy '{strategy}' is live-blocked on {symbol}"

        # 1b. Walk-forward gate — has this strategy + symbol passed
        # out-of-sample validation? Permissive when gate file is absent.
        if self._wf_gate is not None:
            ok, why = self._wf_gate.is_approved(
                app="futures", strategy=strategy, symbol=symbol,
            )
            if not ok:
                return False, f"walk-forward gate: {why}"

        # 2. Session gating — skipped for the adaptive (daily) book, whose
        # entries key off daily-bar timestamps, not intraday sessions.
        if not self.adaptive:
            allowed_now, why_session = strategy_allowed_now(strategy, ts)
            if not allowed_now:
                return False, why_session

        # 3. Expiry gating — block new entries within 5 days of front-month roll
        if is_near_expiry(symbol, ts, threshold_days=5):
            return False, f"{symbol} within 5d of front-month expiry"

        # 4. Risk regulator — daily loss / drawdown / correlation / cooldown
        if self.risk is not None:
            # Approximate intent_notional from price * point_value (1-contract proxy).
            mspec = get_micro_or_full_spec(symbol)
            ref_price = self._last_price_hint.get(symbol, 0.0) if hasattr(self, "_last_price_hint") else 0.0
            if ref_price <= 0 or mspec is None:
                # Conservatively allow when the proxy can't be computed; the
                # broker will still reject if buying power is insufficient.
                intent_notional = 0.0
            else:
                intent_notional = ref_price * mspec.point_value
            ok, why = self.risk.allow_entry(
                symbol=symbol, strategy=strategy, intent_notional=intent_notional,
            )
            if not ok:
                return False, why

        return True, "ok"

    # ── Confidence estimation ─────────────────────────────────────────
    def _estimate_confidence(self, strategy: str, direction: str,
                             raw_score: float) -> tuple[Optional[float], str]:
        """
        Produce a 0-100 probability-of-success estimate from the raw
        strategy score.
        """
        if raw_score is None:
            return None, ""
        raw = max(0.0, min(100.0, float(raw_score)))
        return round(raw, 1), "raw"

    # ── Position management ────────────────────────────────────────────
    def _open_position(self, symbol, strategy, direction, price, atr_val, ts, spec,
                        *, raw_score: float = 0.0):
        # Per-strategy stop/target multipliers (fall back to 1.2/1.8)
        scfg = STRATEGIES.get(strategy, {})
        stop_mult = float(scfg.get("stop_atr_mult", 1.2))
        target_mult = float(scfg.get("target_atr_mult", 1.8))
        stop_dist = max(atr_val * stop_mult, spec["tick"] * 8)
        target_dist = atr_val * target_mult if target_mult >= 1.0 else stop_dist * target_mult
        # Round stop/target to ticks so paper matches what Schwab actually accepts
        if direction == "long":
            stop = round_to_tick(price - stop_dist, spec["tick"], direction=-1)
            target = round_to_tick(price + target_dist, spec["tick"], direction=1)
        else:
            stop = round_to_tick(price + stop_dist, spec["tick"], direction=1)
            target = round_to_tick(price - target_dist, spec["tick"], direction=-1)

        risk_dollars = self.balance * RISK_MODES[self.risk_mode]
        # $ loss per contract if stop hits
        loss_per_contract = stop_dist * spec["point_value"]
        if loss_per_contract <= 0:
            return
        contracts_raw = risk_dollars / loss_per_contract

        # ── Guarded mode: route through the broker. Integer contracts only.
        if self.guarded and self.broker is not None:
            if self.fixed_contracts is not None:
                # adaptive_multi micro books: trade a fixed integer size so the
                # book actually fires (per-trade risk = stop_dist*pv, bounded at
                # the portfolio level by the RiskRegulator DD / daily-loss halts).
                qty = self.fixed_contracts
            else:
                qty = round_qty_futures(contracts_raw)
            if qty <= 0:
                # Sub-1-contract risk on this signal — skip rather than fake a
                # fractional fill that Schwab will never accept.
                self._block_reasons[f"{symbol}:{strategy}"] = (
                    f"qty_too_small (risk ${risk_dollars:.0f} would need "
                    f"{contracts_raw:.2f} contracts; min is 1)"
                )
                return
            quote = Quote(
                symbol=symbol, bid=price - spec["tick"], ask=price + spec["tick"],
                last=price, ts=self._parse_ts(ts),
            )
            order = Order(
                symbol=symbol, side="buy" if direction == "long" else "sell",
                qty=qty, asset_class="futures", order_type="market",
                stop_price=stop, target_price=target, strategy=strategy,
                intent_ts=self._parse_ts(ts),
            )
            fill = self.broker.submit(order, quote)
            if not fill.accepted:
                self._block_reasons[f"{symbol}:{strategy}"] = (
                    f"broker rejected: {fill.rejection_reason}"
                )
                return
            fill_price = fill.fill_price
            contracts = float(fill.qty)
            confidence, conf_source = self._estimate_confidence(
                strategy, direction, raw_score)
            self.positions[symbol] = Position(
                symbol=symbol, strategy=strategy, direction=direction,
                entry_price=fill_price, stop_price=stop, target_price=target,
                contracts=contracts, entry_time=ts, atr_at_entry=atr_val,
                confidence=confidence, confidence_source=conf_source,
            )
            # Inform regulator + persist open trade for crash recovery
            if self.risk is not None:
                notional = contracts * fill_price * spec["point_value"]
                self.risk.record_open(symbol=symbol, notional=notional)
            self._persist_open_position(self.positions[symbol], spec)
            return

        # ── Legacy / static-collector path (no broker, no regulator).
        # Round down to nearest 0.1 contracts (fractional allowed for paper
        # data collection — NOT for live execution).
        contracts = max(round(contracts_raw, 1), 0.1)
        # Apply legacy fixed-slippage on entry
        slip = SLIPPAGE_TICKS * spec["tick"]
        fill_price = price + slip if direction == "long" else price - slip
        confidence, conf_source = self._estimate_confidence(strategy, direction, raw_score)
        self.positions[symbol] = Position(
            symbol=symbol, strategy=strategy, direction=direction,
            entry_price=fill_price, stop_price=stop, target_price=target,
            contracts=contracts, entry_time=ts, atr_at_entry=atr_val,
            confidence=confidence, confidence_source=conf_source,
        )
        # Even in legacy mode, persist the open trade so a crash doesn't
        # orphan it. The static engine never crash-recovers fills, but the
        # JSON snapshot is useful for the controller / public viewer.
        self._persist_open_position(self.positions[symbol], spec)

    def _persist_open_position(self, pos: Position, spec: dict) -> None:
        """Write the open position to trade_log.json immediately on open,
        so a process crash between open and close doesn't lose the trade.
        Closed trades overwrite this entry via _persist_trade."""
        if os.environ.get("BACKTEST_MODE") == "1":
            return
        try:
            log = []
            if os.path.exists(TRADE_LOG_PATH):
                with open(TRADE_LOG_PATH) as f:
                    raw = f.read().strip()
                    if raw:
                        log = json.loads(raw)
            # Remove any prior open snapshot for this symbol + entry_time
            log = [t for t in log if not (
                t.get("status") == "open"
                and t.get("symbol") == pos.symbol
                and t.get("entry_time") == pos.entry_time
            )]
            log.append({
                "symbol": pos.symbol, "strategy": pos.strategy,
                "direction": pos.direction, "entry_time": pos.entry_time,
                "entry_price": pos.entry_price, "stop_price": pos.stop_price,
                "target_price": pos.target_price, "contracts": pos.contracts,
                "atr_at_entry": pos.atr_at_entry, "confidence": pos.confidence,
                "confidence_source": pos.confidence_source, "status": "open",
                # [2026-09-06 F1] carried so a restart during the entry bar
                # keeps the post-entry extremes instead of losing them.
                "post_entry_high": pos.post_entry_high,
                "post_entry_low": pos.post_entry_low,
                "portfolio": self.portfolio_tag,
            })
            with open(TRADE_LOG_PATH, "w") as f:
                json.dump(log, f, indent=2, default=str)
        except Exception as e:
            print(f"[strategy_engine] open-position persist failed: {e}")

    def _manage_position(self, pos: Position, bar_high, bar_low, bar_close, ts, spec):
        """Check if stop or target was hit on this bar. Close if so."""
        hit_stop = (pos.direction == "long" and bar_low <= pos.stop_price) or \
                   (pos.direction == "short" and bar_high >= pos.stop_price)
        hit_target = (pos.direction == "long" and bar_high >= pos.target_price) or \
                     (pos.direction == "short" and bar_low <= pos.target_price)

        if hit_stop and hit_target:
            # Assume stop fills first (conservative)
            self._close_position(pos, pos.stop_price, ts, "stop", spec)
        elif hit_stop:
            self._close_position(pos, pos.stop_price, ts, "stop", spec)
        elif hit_target:
            self._close_position(pos, pos.target_price, ts, "target", spec)

    def _sweep_manage_position(self, pos, df: "pd.DataFrame", spec) -> None:
        """Walk every bar from the position's entry time forward and close at
        the FIRST bar whose high/low breaches stop or target. This is the
        correct implementation of 'has the trade exited yet' — the previous
        last-bar-only version missed exits that happened on intermediate
        bars, leaving phantom-open positions in memory.

        Bars are assumed ordered oldest→newest with a 'datetime' column.
        """
        if df is None or df.empty:
            return
        # Find the first bar whose datetime is > entry_time. That's the first
        # bar that could have closed the trade (entry bar itself doesn't —
        # the position opened at its close).
        try:
            entry_ts = pd.to_datetime(pos.entry_time, utc=True, errors="coerce")
            if pd.isna(entry_ts):
                return
            times = pd.to_datetime(df["datetime"], utc=True, errors="coerce")
        except Exception:
            return
        # Iterate bars after entry. Close on the first TP/SL breach we find.
        after_mask = times > entry_ts
        if not after_mask.any():
            return
        sub = df[after_mask]
        for _, bar in sub.iterrows():
            try:
                high = float(bar["high"])
                low = float(bar["low"])
                bts = bar.get("datetime") if hasattr(bar, "get") else bar["datetime"]
                ts = bts.isoformat() if hasattr(bts, "isoformat") else str(bts)
            except Exception:
                continue
            hit_stop = (pos.direction == "long" and low <= pos.stop_price) or \
                       (pos.direction == "short" and high >= pos.stop_price)
            hit_target = (pos.direction == "long" and high >= pos.target_price) or \
                         (pos.direction == "short" and low <= pos.target_price)
            if hit_stop and hit_target:
                self._close_position(pos, pos.stop_price, ts, "stop", spec)
                return
            if hit_stop:
                self._close_position(pos, pos.stop_price, ts, "stop", spec)
                return
            if hit_target:
                self._close_position(pos, pos.target_price, ts, "target", spec)
                return

    def close_all(self, reason: str = "manual", prices: dict | None = None,
                  ts: str | None = None) -> None:
        """Force-close every open position.

        `prices` ({symbol: price}) wins — backtests pass the final bar's close
        so the end-of-test exit is priced inside the test window. Otherwise
        the last known price (latest_prices, then the newest stored bar).
        Fixed 2026-10-10: this used `load_bars(sym, "1h", 5) or ...`, which was
        always None on the DB path (load_bars needs >= 30 rows) and raised
        "truth value of a DataFrame is ambiguous" on the Schwab path, so the
        end-of-test close never happened.
        """
        for sym, pos in list(self.positions.items()):
            spec = CONTRACT_SPECS.get(sym)
            if not spec:
                continue
            px = (prices or {}).get(sym)
            if px is None:
                px = _last_known_price(sym)
            if px is None:
                print(f"[strategy_engine] close_all: no price for {sym}, left open")
                continue
            self._close_position(pos, float(px), ts or datetime.now(timezone.utc).isoformat(),
                                 reason, spec)

    def _close_position(self, pos: Position, exit_price: float, ts: str, reason: str, spec: dict):
        if self.guarded and self.broker is not None:
            # Route the close through the broker. Reverse-side market order
            # that flattens the position; broker realizes the PnL on its
            # internal book.
            qty = int(round(pos.contracts))
            if qty < 1:
                qty = 1   # safety: at least 1 contract on flatten
            quote = Quote(
                symbol=pos.symbol,
                bid=exit_price - spec["tick"], ask=exit_price + spec["tick"],
                last=exit_price, ts=self._parse_ts(ts),
            )
            close_side = "sell" if pos.direction == "long" else "buy"
            order = Order(
                symbol=pos.symbol, side=close_side, qty=qty,
                asset_class="futures", order_type="market",
                strategy=pos.strategy, intent_ts=self._parse_ts(ts),
            )
            fill = self.broker.submit(order, quote)
            if fill.accepted:
                fill_price = fill.fill_price
                commission = fill.commission * 2  # round-trip (entry + exit)
                if pos.direction == "long":
                    gross = (fill_price - pos.entry_price) * spec["point_value"] * pos.contracts
                else:
                    gross = (pos.entry_price - fill_price) * spec["point_value"] * pos.contracts
                pnl = gross - commission
                fees = commission
            else:
                # Broker rejected the close (shouldn't happen — flattening
                # never requires new buying power). Fall through to legacy
                # math but log so we can audit.
                self._block_reasons[f"{pos.symbol}:close:{pos.strategy}"] = (
                    f"close rejected: {fill.rejection_reason}"
                )
                slip = SLIPPAGE_TICKS * spec["tick"]
                fill_price = exit_price - slip if pos.direction == "long" else exit_price + slip
                if pos.direction == "long":
                    gross = (fill_price - pos.entry_price) * spec["point_value"] * pos.contracts
                else:
                    gross = (pos.entry_price - fill_price) * spec["point_value"] * pos.contracts
                fees = FEE_PER_CONTRACT_PER_SIDE * 2 * pos.contracts
                pnl = gross - fees
        else:
            slip = SLIPPAGE_TICKS * spec["tick"]
            fill_price = exit_price - slip if pos.direction == "long" else exit_price + slip
            if pos.direction == "long":
                gross = (fill_price - pos.entry_price) * spec["point_value"] * pos.contracts
            else:
                gross = (pos.entry_price - fill_price) * spec["point_value"] * pos.contracts
            fees = FEE_PER_CONTRACT_PER_SIDE * 2 * pos.contracts
            pnl = gross - fees

        pnl_pct = (pnl / self.balance) * 100 if self.balance else 0.0
        self.balance += pnl

        tr = TradeReport(
            symbol=pos.symbol,
            strategy=pos.strategy,
            direction=pos.direction,
            entry_time=pos.entry_time,
            entry_price=pos.entry_price,
            exit_time=ts,
            exit_price=fill_price,
            stop_price=pos.stop_price,
            target_price=pos.target_price,
            contracts=pos.contracts,
            pnl_dollars=pnl,
            pnl_pct=pnl_pct,
            fees=fees,
            exit_reason=reason,
            status="closed",
            confidence=pos.confidence,
            confidence_source=pos.confidence_source,
        )
        self.closed.append(tr)
        self._persist_trade(tr)

        # Notify regulator AFTER the close so cooldowns + streak counters
        # have current data when the next bar's entry attempt arrives.
        if self.risk is not None:
            notional = pos.contracts * pos.entry_price * spec["point_value"]
            self.risk.record_close(
                symbol=pos.symbol, strategy=pos.strategy,
                notional=notional, pnl=pnl, reason=reason,
            )
            self.risk.record_equity(self.balance)
            self.risk.advance_bar()

        del self.positions[pos.symbol]
        if self.on_trade_closed:
            try:
                self.on_trade_closed(tr)
            except Exception:
                pass

    # ── Persistence ────────────────────────────────────────────────────
    def _persist_trade(self, tr: TradeReport) -> None:
        # Backtests reuse this engine — never let them write into the live
        # `trades` table (see backtest_all.py which sets BACKTEST_MODE=1).
        if os.environ.get("BACKTEST_MODE") == "1":
            return
        # SQLite
        try:
            conn = sqlite3.connect(DB_PATH)
            # Tolerate older schemas that don't yet have the confidence columns.
            try:
                conn.execute("ALTER TABLE trades ADD COLUMN confidence REAL")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE trades ADD COLUMN confidence_source TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE trades ADD COLUMN book TEXT")
            except sqlite3.OperationalError:
                pass
            conn.execute("""
                INSERT INTO trades (symbol, strategy, direction, entry_time, entry_price,
                                    exit_time, exit_price, stop_price, target_price,
                                    contracts, pnl_dollars, pnl_pct, fees, exit_reason, status,
                                    confidence, confidence_source, book)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (tr.symbol, tr.strategy, tr.direction, tr.entry_time, tr.entry_price,
                  tr.exit_time, tr.exit_price, tr.stop_price, tr.target_price,
                  tr.contracts, tr.pnl_dollars, tr.pnl_pct, tr.fees, tr.exit_reason, tr.status,
                  tr.confidence, tr.confidence_source, self.portfolio_tag))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[strategy_engine] sqlite write failed: {e}")

        # JSON append
        try:
            log = []
            if os.path.exists(TRADE_LOG_PATH):
                with open(TRADE_LOG_PATH) as f:
                    raw = f.read().strip()
                    if raw:
                        log = json.loads(raw)
            log.append(asdict(tr))
            with open(TRADE_LOG_PATH, "w") as f:
                json.dump(log, f, indent=2)
        except Exception as e:
            print(f"[strategy_engine] json write failed: {e}")

    # ── Reporting ──────────────────────────────────────────────────────
    def get_session_report(self) -> dict:
        wins = [t for t in self.closed if t.pnl_dollars > 0]
        losses = [t for t in self.closed if t.pnl_dollars <= 0]
        total_pnl = sum(t.pnl_dollars for t in self.closed)
        return {
            "balance": self.balance,
            "starting_balance": self.starting_balance,
            "total_pnl": total_pnl,
            "total_pnl_pct": (total_pnl / self.starting_balance * 100) if self.starting_balance else 0.0,
            "trades": len(self.closed),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": (len(wins) / len(self.closed) * 100) if self.closed else 0.0,
            "open_positions": len(self.positions),
            "risk_mode": self.risk_mode,
            "enabled_strategies": sorted(self.enabled),
        }

    def open_positions_summary(self) -> list[dict]:
        return [
            {
                "symbol": p.symbol, "strategy": p.strategy, "direction": p.direction,
                "entry_price": p.entry_price, "stop": p.stop_price, "target": p.target_price,
                "contracts": p.contracts, "entry_time": p.entry_time,
            }
            for p in self.positions.values()
        ]

    def record_equity_snapshot(self, min_interval_sec: int = 3600) -> None:
        """Persist a point-in-time equity snapshot for this book so the public
        viewer can chart per-book equity curves (mirrors the crypto/options
        books). Throttled to once per `min_interval_sec` per engine, with the
        first call always recorded so a fresh book shows its $10k start. No-op
        under BACKTEST_MODE so replays never touch the live table."""
        if os.environ.get("BACKTEST_MODE") == "1":
            return
        now = datetime.now(timezone.utc)
        last = getattr(self, "_last_snap_dt", None)
        if last is not None and (now - last).total_seconds() < min_interval_sec:
            return
        try:
            total_pnl = sum(t.pnl_dollars for t in self.closed)
            total_pnl_pct = (total_pnl / self.starting_balance * 100) if self.starting_balance else 0.0
            conn = sqlite3.connect(DB_PATH, timeout=5)
            conn.execute("PRAGMA busy_timeout=3000")
            # Defensive create so a not-yet-migrated DB doesn't crash the book.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    book TEXT NOT NULL, ts TEXT NOT NULL, balance REAL NOT NULL,
                    total_pnl REAL, total_pnl_pct REAL, open_positions INTEGER,
                    PRIMARY KEY (book, ts)
                )
            """)
            conn.execute(
                "INSERT OR REPLACE INTO equity_snapshots "
                "(book, ts, balance, total_pnl, total_pnl_pct, open_positions) "
                "VALUES (?,?,?,?,?,?)",
                (self.portfolio_tag, now.isoformat(), self.balance,
                 total_pnl, total_pnl_pct, len(self.positions)),
            )
            conn.commit()
            conn.close()
            self._last_snap_dt = now
        except Exception as e:
            print(f"[strategy_engine] equity snapshot failed: {e}")


def _last_known_price(symbol: str) -> Optional[float]:
    """Latest live quote, else the newest stored bar's close (1h, then 1d)."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        row = conn.execute("SELECT last FROM latest_prices WHERE symbol=?", (symbol,)).fetchone()
        conn.close()
        if row and row[0] is not None:
            return float(row[0])
    except sqlite3.Error:
        pass
    for tf in ("1h", "1d"):
        df = load_bars(symbol, tf, 30)
        if df is not None and not df.empty:
            return float(df["close"].iloc[-1])
    return None


# ─── Simple backtest / test harness ─────────────────────────────────────
def backtest_symbol(symbol: str, timeframe: str = "1d", bars: int = 500,
                    strategies: list[str] | None = None,
                    starting_balance: float = 10_000.0,
                    risk_mode: str = "moderate") -> dict:
    """Walk-forward backtest on one symbol. Returns session report + trade list."""
    df = load_bars(symbol, timeframe, bars)
    if df is None:
        return {"error": f"no data for {symbol} {timeframe}"}

    eng = StrategyEngine(
        starting_balance=starting_balance,
        risk_mode=risk_mode,
        enabled_strategies=strategies,
    )
    # Walk bar by bar so entries/exits use only past data
    for i in range(60, len(df)):
        sub = df.iloc[: i + 1].copy()
        eng.step(symbol, sub, timeframe=timeframe)
    # Close anything still open at the LAST bar of the test (not today's price).
    eng.close_all("end_of_test", prices={symbol: float(df["close"].iloc[-1])},
                  ts=df["datetime"].iloc[-1].isoformat())
    rep = eng.get_session_report()
    rep["trades_detail"] = [asdict(t) for t in eng.closed]
    return rep


def main():
    ap = argparse.ArgumentParser(description="Futures paper trading engine")
    ap.add_argument("--test", action="store_true", help="Run a walk-forward backtest")
    ap.add_argument("--symbol", default="ES=F")
    ap.add_argument("--timeframe", default="1d")
    ap.add_argument("--bars", type=int, default=500)
    args = ap.parse_args()

    if args.test:
        # A test run must never write into the live trades/equity tables
        # (_persist_trade and the snapshot writer honor this flag).
        os.environ["BACKTEST_MODE"] = "1"
        print(f"Backtesting {args.symbol} {args.timeframe} ({args.bars} bars)")
        rep = backtest_symbol(args.symbol, args.timeframe, args.bars)
        for k, v in rep.items():
            if isinstance(v, float):
                print(f"  {k:<22} {v:.2f}")
            else:
                print(f"  {k:<22} {v}")
    else:
        eng = StrategyEngine()
        print("Engine initialized. Use --test to run a backtest.")
        print(f"Risk mode: {eng.risk_mode}")
        print(f"Enabled strategies: {sorted(eng.enabled)}")


if __name__ == "__main__":
    main()
