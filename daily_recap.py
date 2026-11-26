"""
Consolidated daily recap — one email at 4 PM ET on weekdays covering both
crypto autopilot and futures books. Replaces the old crypto 8 AM recap and
the futures 4 PM recap with a single deliverable.

Called from futures-app run_autopilot.py:DailyReportWorker.

    daily_recap.send(engine, autopilot, market_overview_text, ai_market_text, now_et)

Or run standalone for a test send:
    python3 daily_recap.py --test
"""

from __future__ import annotations

import argparse
import os
import smtplib
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    from datetime import timezone as _tz
    ET = _tz(timedelta(hours=-4))

CRYPTO_DB = "/home/joe/crypto-app/prices.db"


# ─── data shapes ────────────────────────────────────────────────────────────

@dataclass
class TradeRow:
    symbol: str
    direction: str
    strategy: str
    entry: float
    exit: float | None
    pnl: float
    fees: float
    reason: str
    confidence: float | None = None


@dataclass
class CryptoBlock:
    balance: float = 0.0
    starting: float = 10000.0
    total_pnl: float = 0.0
    total_pnl_pct: float = 0.0
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    window_pnl: float = 0.0
    window_trades: int = 0
    window_wins: int = 0
    window_fees: float = 0.0
    window_funding: float = 0.0
    open_positions: list[dict] = field(default_factory=list)
    closed_today: list[TradeRow] = field(default_factory=list)
    ai_outlook: str = ""


@dataclass
class FuturesBlock:
    balance: float = 0.0
    starting: float = 0.0
    total_pnl: float = 0.0
    total_pnl_pct: float = 0.0
    trades: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    open_positions: int = 0
    risk_mode: str = "—"
    closed_today: list[TradeRow] = field(default_factory=list)
    ai_market_report: str = ""
    confidence_p95: float | None = None
    confidence_n: int = 0


# ─── crypto DB query ────────────────────────────────────────────────────────

def query_crypto(now_et: datetime, db_path: str = CRYPTO_DB) -> CryptoBlock:
    block = CryptoBlock()
    if not os.path.exists(db_path):
        return block
    cutoff_et = now_et.replace(hour=16, minute=0, second=0, microsecond=0) - timedelta(days=1)
    cutoff_utc = cutoff_et.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    con.execute("PRAGMA busy_timeout=3000")
    try:
        row = con.execute(
            "SELECT balance, total_trades, total_wins, total_pnl "
            "FROM paper_portfolios WHERE name='autopilot'"
        ).fetchone()
        if row:
            block.balance = float(row[0] or 0)
            block.total_trades = int(row[1] or 0)
            block.wins = int(row[2] or 0)
            block.losses = block.total_trades - block.wins
            block.total_pnl = float(row[3] or 0)
            block.total_pnl_pct = (block.total_pnl / block.starting * 100) if block.starting else 0.0
            block.win_rate = (block.wins / block.total_trades * 100) if block.total_trades else 0.0

        closed = con.execute(
            "SELECT strategy, direction, entry_price, exit_price, exit_reason, "
            "pnl_net, total_fees, total_funding, num_contracts "
            "FROM paper_trades WHERE portfolio='autopilot' AND status='closed' "
            "AND exit_time >= ? ORDER BY exit_time DESC LIMIT 12",
            (cutoff_utc,),
        ).fetchall()
        for r in closed:
            pnl = float(r[5] or 0)
            block.window_trades += 1
            block.window_pnl += pnl
            block.window_fees += float(r[6] or 0)
            block.window_funding += float(r[7] or 0)
            if pnl > 0:
                block.window_wins += 1
            block.closed_today.append(TradeRow(
                symbol="—", direction=str(r[1] or "").upper(),
                strategy=str(r[0] or ""),
                entry=float(r[2] or 0),
                exit=float(r[3] or 0),
                pnl=pnl, fees=float(r[6] or 0),
                reason=str(r[4] or "—"),
            ))

        opens = con.execute(
            "SELECT strategy, direction, entry_price, stop_price, target_price, "
            "num_contracts, entry_time "
            "FROM paper_trades WHERE portfolio='autopilot' AND status='open' "
            "ORDER BY entry_time"
        ).fetchall()
        block.open_positions = [
            {
                "strategy": r[0], "direction": str(r[1] or "").upper(),
                "entry": float(r[2] or 0), "stop": float(r[3] or 0),
                "target": float(r[4] or 0), "contracts": float(r[5] or 0),
                "entry_time": r[6],
            }
            for r in opens
        ]
    finally:
        con.close()
    return block


# ─── styling ────────────────────────────────────────────────────────────────

P = {
    "bg": "#f7f7f8", "card": "#ffffff", "border": "#e5e7eb",
    "text": "#0f172a", "muted": "#64748b", "subtle": "#94a3b8",
    "row_alt": "#f8fafc", "rule": "#f1f5f9",
    "green": "#15803d", "red": "#b91c1c", "amber": "#b45309",
    "blue": "#2563eb", "thesis_bg": "#f8fafc", "thesis_rule": "#cbd5e1",
}


def _money(v: float) -> str:
    return f"${v:,.2f}"


def _signed_money(v: float) -> str:
    sign = "+" if v >= 0 else "−"
    return f"{sign}${abs(v):,.2f}"


def _pnl_color(v: float) -> str:
    return P["green"] if v > 0 else (P["red"] if v < 0 else P["muted"])


def _h_cell() -> str:
    return (
        f"padding:7px 8px;border-bottom:1px solid {P['border']};font-size:11px;"
        f"letter-spacing:.04em;color:{P['muted']};text-transform:uppercase;"
        f"font-weight:500;"
    )


def _td(text_align: str = "left", color: str | None = None, weight: str = "400") -> str:
    return (
        f"padding:7px 8px;border-bottom:1px solid {P['rule']};font-size:12px;"
        f"text-align:{text_align};color:{color or P['text']};font-weight:{weight};"
        f"font-variant-numeric:tabular-nums;"
    )


def _kv_row(label: str, value: str, value_color: str | None = None, bold: bool = True) -> str:
    return (
        f"<tr><td style=\"padding:5px 0;font-size:13px;color:{P['muted']};\">{label}</td>"
        f"<td style=\"padding:5px 0;font-size:13px;text-align:right;color:{value_color or P['text']};"
        f"font-weight:{'600' if bold else '400'};font-variant-numeric:tabular-nums;\">{value}</td></tr>"
    )


def _summary_card(title: str, accent: str, kv_rows_html: str) -> str:
    return f"""
<tr><td style="padding:10px 22px 4px 22px;">
  <div style="background:{P['row_alt']};border:1px solid {P['border']};border-radius:10px;padding:14px 16px;">
    <div style="font-size:11px;letter-spacing:.08em;color:{accent};text-transform:uppercase;font-weight:600;margin-bottom:8px;">{title}</div>
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0">{kv_rows_html}</table>
  </div>
</td></tr>"""


def _trade_table_html(rows: list[TradeRow], show_strategy: bool = True, show_confidence: bool = False) -> str:
    if not rows:
        return f"<div style=\"padding:8px 0;font-size:12px;color:{P['muted']};\">(no trades closed in window)</div>"
    head = f"<tr style=\"background:{P['row_alt']};\">"
    head += f"<th align=\"left\" style=\"{_h_cell()}\">Symbol</th>"
    if show_strategy:
        head += f"<th align=\"left\" style=\"{_h_cell()}\">Strategy</th>"
    head += f"<th align=\"left\" style=\"{_h_cell()}\">Dir</th>"
    head += f"<th align=\"right\" style=\"{_h_cell()}\">Entry</th>"
    head += f"<th align=\"right\" style=\"{_h_cell()}\">Exit</th>"
    head += f"<th align=\"left\" style=\"{_h_cell()}\">Reason</th>"
    if show_confidence:
        head += f"<th align=\"right\" style=\"{_h_cell()}\">Conf</th>"
    head += f"<th align=\"right\" style=\"{_h_cell()}\">Fees</th>"
    head += f"<th align=\"right\" style=\"{_h_cell()}\">P&amp;L</th>"
    head += "</tr>"

    body = ""
    for r in rows:
        dir_color = P["green"] if r.direction == "LONG" else P["red"]
        body += "<tr>"
        body += f"<td style=\"{_td('left', weight='600')}\">{r.symbol or '—'}</td>"
        if show_strategy:
            body += f"<td style=\"{_td('left', P['muted'])}\">{r.strategy or '—'}</td>"
        body += f"<td style=\"{_td('left', dir_color)}\">{r.direction.lower()}</td>"
        body += f"<td style=\"{_td('right')}\">{r.entry:,.2f}</td>"
        body += f"<td style=\"{_td('right')}\">{(r.exit or 0):,.2f}</td>"
        body += f"<td style=\"{_td('left', P['muted'])}\">{r.reason}</td>"
        if show_confidence:
            cval = f"{r.confidence:.0f}%" if r.confidence is not None else "—"
            body += f"<td style=\"{_td('right', P['muted'])}\">{cval}</td>"
        body += f"<td style=\"{_td('right', P['amber'])}\">{_money(r.fees)}</td>"
        body += f"<td style=\"{_td('right', _pnl_color(r.pnl), '600')}\">{_signed_money(r.pnl)}</td>"
        body += "</tr>"

    return f"<table role=\"presentation\" width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" style=\"border-collapse:collapse;\">{head}{body}</table>"


def _open_positions_html(rows: list[dict]) -> str:
    if not rows:
        return f"<div style=\"padding:8px 0;font-size:12px;color:{P['muted']};\">(no open positions)</div>"
    head = (
        f"<tr style=\"background:{P['row_alt']};\">"
        f"<th align=\"left\" style=\"{_h_cell()}\">Strategy</th>"
        f"<th align=\"left\" style=\"{_h_cell()}\">Dir</th>"
        f"<th align=\"right\" style=\"{_h_cell()}\">Entry</th>"
        f"<th align=\"right\" style=\"{_h_cell()}\">Stop</th>"
        f"<th align=\"right\" style=\"{_h_cell()}\">Target</th>"
        f"<th align=\"right\" style=\"{_h_cell()}\">Ct</th>"
        f"</tr>"
    )
    body = ""
    for r in rows:
        dcol = P["green"] if r["direction"] == "LONG" else P["red"]
        body += (
            f"<tr>"
            f"<td style=\"{_td('left', weight='600')}\">{r['strategy']}</td>"
            f"<td style=\"{_td('left', dcol)}\">{r['direction'].lower()}</td>"
            f"<td style=\"{_td('right')}\">{r['entry']:,.2f}</td>"
            f"<td style=\"{_td('right', P['red'])}\">{r['stop']:,.2f}</td>"
            f"<td style=\"{_td('right', P['green'])}\">{r['target']:,.2f}</td>"
            f"<td style=\"{_td('right', P['muted'])}\">{r['contracts']:g}</td>"
            f"</tr>"
        )
    return f"<table role=\"presentation\" width=\"100%\" cellspacing=\"0\" cellpadding=\"0\" style=\"border-collapse:collapse;\">{head}{body}</table>"


def _section_header(title: str, sub: str) -> str:
    return f"""
<tr><td style="padding:18px 22px 6px 22px;border-top:1px solid {P['rule']};">
  <div style="font-size:13px;font-weight:600;color:{P['text']};letter-spacing:.02em;">{title}</div>
  <div style="font-size:12px;color:{P['muted']};margin-top:2px;">{sub}</div>
</td></tr>"""


def _details_block(summary: str, body_html: str) -> str:
    if not body_html.strip():
        return ""
    return f"""
<tr><td style="padding:6px 22px 4px 22px;">
<details>
  <summary style="cursor:pointer;font-size:12px;color:{P['blue']};font-weight:500;list-style:none;outline:none;">▸ {summary}</summary>
  <div style="font-size:12px;color:{P['text']};margin-top:6px;padding:10px 12px;background:{P['thesis_bg']};border-left:3px solid {P['thesis_rule']};border-radius:4px;line-height:1.55;">
    {body_html}
  </div>
</details>
</td></tr>"""


def render_html(crypto: CryptoBlock, futures: FuturesBlock, now_et: datetime) -> str:
    combined_today_pnl = crypto.window_pnl + futures.total_pnl
    combined_balance = crypto.balance + futures.balance
    combined_color = _pnl_color(combined_today_pnl)

    top_kvs = (
        _kv_row("Combined balance", _money(combined_balance))
        + _kv_row("Today's P&amp;L", _signed_money(combined_today_pnl), combined_color)
        + _kv_row("Trades closed today",
                  f"{crypto.window_trades + futures.trades}  ({crypto.window_wins + futures.wins}W)")
    )

    crypto_kvs = (
        _kv_row("Balance", _money(crypto.balance))
        + _kv_row("Total P&amp;L", f"{_signed_money(crypto.total_pnl)}  ({crypto.total_pnl_pct:+.2f}%)", _pnl_color(crypto.total_pnl))
        + _kv_row("Window P&amp;L (24h)", _signed_money(crypto.window_pnl), _pnl_color(crypto.window_pnl))
        + _kv_row("Window trades",
                  f"{crypto.window_trades}  ({crypto.window_wins}W / {crypto.window_trades - crypto.window_wins}L)")
        + _kv_row("Lifetime trades",
                  f"{crypto.total_trades}  (WR {crypto.win_rate:.0f}%)")
        + _kv_row("Open positions", str(len(crypto.open_positions)))
    )

    fut_kvs = (
        _kv_row("Balance", _money(futures.balance))
        + _kv_row("Session P&amp;L",
                  f"{_signed_money(futures.total_pnl)}  ({futures.total_pnl_pct:+.2f}%)",
                  _pnl_color(futures.total_pnl))
        + _kv_row("Trades", f"{futures.trades}  (WR {futures.win_rate:.0f}%)")
        + _kv_row("Open positions", str(futures.open_positions))
        + _kv_row("Risk mode", futures.risk_mode, bold=False)
    )
    if futures.confidence_p95 is not None:
        fut_kvs += _kv_row(
            "95th percentile conf",
            f"{futures.confidence_p95:.1f} (n={futures.confidence_n})",
            bold=False,
        )

    crypto_trades = _trade_table_html(crypto.closed_today, show_strategy=True)
    fut_trades = _trade_table_html(futures.closed_today, show_strategy=True, show_confidence=True)
    crypto_opens = _open_positions_html(crypto.open_positions)

    crypto_outlook_html = _details_block(
        "Show crypto AI outlook",
        (crypto.ai_outlook or "(no outlook captured)").replace("\n", "<br>"),
    )
    fut_outlook_html = _details_block(
        "Show futures AI market report",
        (futures.ai_market_report or "(no report captured)").replace("\n", "<br>"),
    )

    return f"""<!doctype html>
<html><body style="margin:0;padding:0;background:{P['bg']};font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text',Segoe UI,Helvetica,Arial,sans-serif;color:{P['text']};">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{P['bg']};">
<tr><td align="center">
<table role="presentation" width="660" cellspacing="0" cellpadding="0" style="max-width:660px;background:{P['card']};border:1px solid {P['border']};border-radius:12px;margin:24px 12px;">

<tr><td style="padding:18px 22px 6px 22px;">
  <div style="font-size:11px;letter-spacing:.08em;color:{P['muted']};text-transform:uppercase;font-weight:600;">Daily Trading Recap · {now_et.strftime('%-I:%M %p ET')}</div>
  <div style="font-size:18px;font-weight:600;margin-top:4px;color:{P['text']};">
    {now_et.strftime('%A, %B %-d, %Y')}
  </div>
  <div style="font-size:12px;color:{P['muted']};margin-top:4px;">
    Crypto autopilot + futures session, end of regular trading hours.
  </div>
</td></tr>

{_summary_card('Combined snapshot', P['blue'], top_kvs)}

{_section_header('Crypto autopilot', 'Window: 4 PM yesterday → now ET')}
{_summary_card('Crypto totals', P['blue'], crypto_kvs)}
<tr><td style="padding:8px 22px 4px 22px;font-size:12px;font-weight:600;color:{P['muted']};text-transform:uppercase;letter-spacing:.04em;">Open positions</td></tr>
<tr><td style="padding:0 22px 6px 22px;">{crypto_opens}</td></tr>
<tr><td style="padding:8px 22px 4px 22px;font-size:12px;font-weight:600;color:{P['muted']};text-transform:uppercase;letter-spacing:.04em;">Trades closed in window</td></tr>
<tr><td style="padding:0 22px 6px 22px;">{crypto_trades}</td></tr>
{crypto_outlook_html}

{_section_header('Futures session', f"Engine state, {futures.trades} closed trades")}
{_summary_card('Futures totals', P['blue'], fut_kvs)}
<tr><td style="padding:8px 22px 4px 22px;font-size:12px;font-weight:600;color:{P['muted']};text-transform:uppercase;letter-spacing:.04em;">Recent trades</td></tr>
<tr><td style="padding:0 22px 6px 22px;">{fut_trades}</td></tr>
{fut_outlook_html}

<tr><td style="padding:14px 22px 18px 22px;font-size:11px;color:{P['subtle']};border-top:1px solid {P['rule']};line-height:1.5;">
  Daily recap · adamserver · weekdays at 4 PM ET when the regular session closes. Replaces the prior crypto morning recap and futures-only daily.
</td></tr>

</table>
</td></tr>
</table>
</body></html>
"""


def render_text(crypto: CryptoBlock, futures: FuturesBlock, now_et: datetime) -> str:
    out = [
        f"Daily Trading Recap — {now_et.strftime('%A %b %-d %-I:%M %p ET')}",
        "=" * 60,
        f"Combined balance: {_money(crypto.balance + futures.balance)}",
        f"Today's P&L: {_signed_money(crypto.window_pnl + futures.total_pnl)}",
        f"Trades closed today: {crypto.window_trades + futures.trades}",
        "",
        "── Crypto autopilot ──",
        f"  Balance {_money(crypto.balance)} | Total P&L {_signed_money(crypto.total_pnl)} ({crypto.total_pnl_pct:+.2f}%)",
        f"  Window (24h): {crypto.window_trades} trades, P&L {_signed_money(crypto.window_pnl)}",
        f"  Open positions: {len(crypto.open_positions)} | Lifetime trades {crypto.total_trades} (WR {crypto.win_rate:.0f}%)",
        "",
        "── Futures session ──",
        f"  Balance {_money(futures.balance)} | Session P&L {_signed_money(futures.total_pnl)} ({futures.total_pnl_pct:+.2f}%)",
        f"  Trades {futures.trades} (WR {futures.win_rate:.0f}%) | Open positions {futures.open_positions} | Risk {futures.risk_mode}",
        "",
    ]
    if futures.ai_market_report:
        out += ["── Futures AI market report ──", futures.ai_market_report, ""]
    return "\n".join(out)


# ─── send ───────────────────────────────────────────────────────────────────

def _admin_recipient() -> str:
    return (os.environ.get("BALDWETCOBY_EMAIL_TO")
            or os.environ.get("GMAIL_USER")
            or "baldwetcoby@gmail.com")


def _send(subject: str, html_body: str, text_body: str) -> bool:
    if os.environ.get("EMAIL_DELIVERABLES", "1") == "0":
        print("[daily_recap] deliverable email muted (EMAIL_DELIVERABLES=0)", flush=True)
        return False
    user = os.environ.get("GMAIL_USER", "")
    pw = os.environ.get("GMAIL_APP_PASSWORD", "")
    to = _admin_recipient()
    if not user or not pw or not to:
        print("[daily_recap] email not configured — skipping", flush=True)
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw)
            s.sendmail(user, [to], msg.as_string())
        print(f"[daily_recap] sent to {to}: {subject}", flush=True)
        return True
    except Exception as e:
        print(f"[daily_recap] send failed: {e}", flush=True)
        return False


def send(
    futures_engine: Any,
    futures_autopilot: Any,
    futures_market_text: str,
    futures_ai_text: str,
    confidence_p95: float | None,
    confidence_n: int,
    now_et: datetime | None = None,
) -> bool:
    """Build futures block from in-memory engine state, fetch crypto from DB, send email."""
    now_et = now_et or datetime.now(ET)
    crypto = query_crypto(now_et)
    crypto.ai_outlook = ""
    if futures_autopilot is not None:
        try:
            crypto.ai_outlook = (futures_autopilot.last_decision or {}).get("reasoning", "") or ""
        except Exception:
            pass

    fut = FuturesBlock()
    fut.ai_market_report = futures_ai_text or ""
    fut.confidence_p95 = confidence_p95
    fut.confidence_n = confidence_n
    if futures_engine is not None:
        try:
            rep = futures_engine.get_session_report()
            fut.balance = float(rep.get("balance") or 0)
            fut.starting = float(rep.get("starting_balance") or 0)
            fut.total_pnl = float(rep.get("total_pnl") or 0)
            fut.total_pnl_pct = float(rep.get("total_pnl_pct") or 0)
            fut.trades = int(rep.get("trades") or 0)
            fut.wins = int(rep.get("wins") or 0)
            fut.losses = int(rep.get("losses") or 0)
            fut.win_rate = float(rep.get("win_rate") or 0)
            fut.open_positions = int(rep.get("open_positions") or 0)
            fut.risk_mode = str(rep.get("risk_mode") or "—")
            for t in (futures_engine.closed[-12:] if hasattr(futures_engine, "closed") else []):
                fut.closed_today.append(TradeRow(
                    symbol=str(getattr(t, "symbol", "—")),
                    direction=str(getattr(t, "direction", "")).upper(),
                    strategy=str(getattr(t, "strategy", "")),
                    entry=float(getattr(t, "entry_price", 0) or 0),
                    exit=float(getattr(t, "exit_price", 0) or 0),
                    pnl=float(getattr(t, "pnl_dollars", 0) or 0),
                    fees=float(getattr(t, "fees", 0) or 0),
                    reason=str(getattr(t, "exit_reason", "—")),
                    confidence=getattr(t, "confidence", None),
                ))
        except Exception as e:
            print(f"[daily_recap] futures engine unpack failed: {e}", flush=True)

    subject = (
        f"[DAILY RECAP] {now_et.strftime('%a %b %-d')} · "
        f"today {_signed_money(crypto.window_pnl + fut.total_pnl)} · "
        f"{crypto.window_trades + fut.trades} trades"
    )
    return _send(subject, render_html(crypto, fut, now_et), render_text(crypto, fut, now_et))


# ─── test path ──────────────────────────────────────────────────────────────

def _synthetic_futures() -> FuturesBlock:
    fut = FuturesBlock(
        balance=10742.18, starting=10000.0, total_pnl=742.18, total_pnl_pct=7.42,
        trades=23, wins=14, losses=9, win_rate=60.9, open_positions=3,
        risk_mode="balanced", confidence_p95=88.4, confidence_n=72,
    )
    fut.closed_today = [
        TradeRow("ES=F", "LONG", "donchian_break_20", 5781.25, 5798.50, 158.75, 8.50, "target_hit", confidence=86.0),
        TradeRow("NQ=F", "LONG", "ema_cross_50_200", 27110.00, 27066.50, -82.50, 9.00, "stop_hit", confidence=72.0),
        TradeRow("CL=F", "SHORT", "macd_div_h1", 78.42, 77.61, 124.40, 5.00, "claude_close", confidence=91.0),
        TradeRow("GC=F", "LONG", "rsi_oversold", 2841.20, 2849.10, 79.00, 5.00, "target_hit", confidence=68.0),
    ]
    fut.ai_market_report = (
        "Equity futures continued the breadth expansion into the close — ES led with "
        "+0.6% on healthy volume and NQ tagged a new 5-day high. Crude reversed mid-"
        "session as Hormuz language softened; the short book caught the move cleanly. "
        "Gold respected the 2840 floor for the third session in a row.\n\n"
        "Confidence percentile sat right at 88 — quiet day for high-conviction alerts."
    )
    return fut


def _main_test() -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv("/home/joe/futures-app/.env")
    except Exception:
        pass

    now_et = datetime.now(ET)
    crypto = query_crypto(now_et)
    crypto.ai_outlook = (
        "BTC range trade intact; ETF flow streak continued overnight (+$167M IBIT). "
        "Holding the bull-flag setup and watching $79.5K April high for breakout "
        "confirmation. No position adds without a clean reclaim of EMA50."
    )
    fut = _synthetic_futures()
    subject = (
        f"[DAILY RECAP TEST] {now_et.strftime('%a %b %-d')} · "
        f"today {_signed_money(crypto.window_pnl + fut.total_pnl)} · "
        f"{crypto.window_trades + fut.trades} trades"
    )
    return 0 if _send(subject, render_html(crypto, fut, now_et), render_text(crypto, fut, now_et)) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="send a synthetic recap to baldwetcoby")
    args = ap.parse_args()
    if args.test:
        sys.exit(_main_test())
    print("nothing to do — call send() from run_autopilot.py, or pass --test")
    sys.exit(0)
