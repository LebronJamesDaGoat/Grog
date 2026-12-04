#!/usr/bin/env python3
"""Emit practice-desk dashboard JSON for the Canvas snapshot.

PAPER TRADING ONLY. Reads desk.db; never reads HELIUS_API_KEY or .webhook_secret.

Usage:
  python3 /workspace/practice-desk/dashboard_data.py
      writes /workspace/practice-desk/dashboard.json and prints the same JSON to stdout
  python3 /workspace/practice-desk/dashboard_data.py --stdout
      stdout only (no file write)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import BASE, connect, fmt_la, now  # noqa: E402
from scan import CONFIG  # noqa: E402

OUT_PATH = os.path.join(BASE, "dashboard.json")
SLIP = float(CONFIG["SLIPPAGE_PCT"])
STOP = float(CONFIG["STOP_LOSS_PCT"])
TP = float(CONFIG["TAKE_PROFIT_PCT"])
# Positions opened before this instant were $100; at/after, $1,000.
SIZE_CUTOVER_PT = "Dec 2, 12:36 PM PT"


def price_str(x):
    if x is None:
        return "—"
    if x < 0.001:
        return f"{x:.3e}"
    return f"{x:.6f}".rstrip("0").rstrip(".")


def usd_str(x, signed=True):
    if signed:
        sign = "−" if x < 0 else ("+" if x > 0 else "")
        return f"{sign}${abs(x):,.2f}"
    return f"${x:,.2f}"


def pct_str(x):
    sign = "−" if x < 0 else ("+" if x > 0 else "")
    return f"{sign}{abs(x):.1f}%"


def held_label(seconds):
    if seconds is None or seconds < 0:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    if m:
        return f"{m}m"
    return f"{s}s"


def clean_text(s, limit=80):
    """Neutralize anything that could break a JS string or look like a secret."""
    if s is None:
        return ""
    t = str(s)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t)
    t = t.replace("\u2028", " ").replace("\u2029", " ")
    if len(t) > limit:
        t = t[: limit - 1] + "…"
    return t


def reason_key(r):
    return re.sub(r"\(.*\)", "", r).strip()


REASON_LABELS = {
    "too_new": "Too new",
    "too_old": "Too old",
    "low_liquidity": "Low liquidity",
    "thin_activity": "Thin activity",
    "liquidity_unknown": "Liquidity unknown",
    "no_liq_data": "No liquidity data",
    "bonding_curve": "Bonding curve",
    "no_price_or_liquidity_data": "No price or liquidity",
    "sell_pressure": "Sell pressure",
    "suspicious_buy_ratio": "Suspicious buy ratio",
    "already_traded": "Already traded",
}


def reason_label(key):
    if key in REASON_LABELS:
        return REASON_LABELS[key]
    if key.startswith("rugcheck_danger"):
        return "RugCheck danger"
    if key.startswith("rugcheck"):
        return "RugCheck"
    if key.startswith("helius"):
        return "Helius check"
    if key.startswith("top10"):
        return "Top-10 holders"
    if key.startswith("creator"):
        return "Creator holding"
    return clean_text(key.replace("_", " ").strip().capitalize(), 40)


def mark_pnl(qty, last_price, size_usd, banked=0.0):
    val = qty * last_price * (1 - SLIP / 100) + banked
    pnl = val - size_usd
    pct = pnl / size_usd * 100 if size_usd else 0.0
    return pnl, pct


def dex_url(pair):
    return f"https://dexscreener.com/solana/{pair}"


def pick_labels(n):
    """Indexes that should keep a time label (first, last, and ~4 in between)."""
    if n <= 6:
        return set(range(n))
    keep = {0, n - 1}
    for i in range(1, 5):
        keep.add(round(i * (n - 1) / 5))
    return keep


def build(db):
    t = now()
    positions = [dict(r) for r in db.execute("SELECT * FROM positions ORDER BY opened_at, id")]
    openp = [p for p in positions if p["status"] == "open"]
    closed = [p for p in positions if p["status"] == "closed"]

    unreal = 0.0
    open_rows = []
    for p in openp:
        last = p["last_price"] or p["entry_price"]
        pnl, pct = mark_pnl(p["qty"], last, p["size_usd"], (p["partial_proceeds_usd"] if "partial_proceeds_usd" in p.keys() else 0) or 0)
        unreal += pnl
        as_of = p["last_priced_at"] or t
        to_stop = pct - STOP
        to_tp = TP - pct
        if to_stop >= 0:
            stop_display = f"{to_stop:.0f} pp"
            stop_state = "above"
        else:
            stop_display = f"{abs(to_stop):.0f} pp through"
            stop_state = "through"
        open_rows.append({
            "id": p["id"],
            "symbol": clean_text(p["symbol"], 32),
            "pair": clean_text(p["pair"], 64),
            "dex_url": dex_url(p["pair"]),
            "opened_at": p["opened_at"],
            "opened_at_pt": fmt_la(p["opened_at"], "%b %-d, %-I:%M %p"),
            "entry_price": p["entry_price"],
            "entry_price_display": price_str(p["entry_price"]),
            "current_price": last,
            "current_price_display": price_str(last),
            "size_usd": p["size_usd"],
            "size_display": usd_str(p["size_usd"], signed=False),
            "qty": p["qty"],
            "pnl_usd": pnl,
            "pnl_usd_display": usd_str(pnl),
            "pnl_pct": pct,
            "pnl_pct_display": pct_str(pct),
            "held_seconds": as_of - p["opened_at"],
            "held_label": held_label(as_of - p["opened_at"]),
            "to_stop_pp": to_stop,
            "to_stop_display": stop_display,
            "to_stop_state": stop_state,
            "to_tp_pp": to_tp,
            "to_tp_display": f"{to_tp:.0f} pp",
            "last_priced_at": p["last_priced_at"],
            "last_priced_at_pt": fmt_la(p["last_priced_at"], "%-I:%M %p"),
            "score": p["score"],
        })
    open_rows.sort(key=lambda r: r["pnl_usd"], reverse=True)

    closed_rows = []
    wins = 0
    losses = 0
    for p in closed:
        if (p["pnl_usd"] or 0) > 0:
            wins += 1
        else:
            losses += 1
        held = (p["closed_at"] or t) - p["opened_at"]
        reason = clean_text(p["exit_reason"] or "", 60)
        reason_display = reason.replace("stop_loss", "Stop loss").replace("take_profit", "Take profit")
        reason_display = reason_display.replace("max_hold", "Max hold").replace("liq_collapse", "Liquidity collapse")
        reason_display = reason_display.replace("unreadable", "Pair unreadable")
        closed_rows.append({
            "id": p["id"],
            "symbol": clean_text(p["symbol"], 32),
            "pair": clean_text(p["pair"], 64),
            "dex_url": dex_url(p["pair"]),
            "opened_at": p["opened_at"],
            "opened_at_pt": fmt_la(p["opened_at"], "%b %-d, %-I:%M %p"),
            "closed_at": p["closed_at"],
            "closed_at_pt": fmt_la(p["closed_at"], "%b %-d, %-I:%M %p"),
            "entry_price": p["entry_price"],
            "entry_price_display": price_str(p["entry_price"]),
            "exit_price": p["exit_price"],
            "exit_price_display": price_str(p["exit_price"]),
            "size_usd": p["size_usd"],
            "size_display": usd_str(p["size_usd"], signed=False),
            "pnl_usd": p["pnl_usd"] or 0.0,
            "pnl_usd_display": usd_str(p["pnl_usd"] or 0.0),
            "pnl_pct": p["pnl_pct"] or 0.0,
            "pnl_pct_display": pct_str(p["pnl_pct"] or 0.0),
            "exit_reason": reason,
            "exit_reason_display": reason_display,
            "held_label": held_label(held),
        })
    closed_rows.sort(key=lambda r: r["closed_at"] or 0, reverse=True)

    realized = db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE status='closed'").fetchone()[0] or 0.0
    total = realized + unreal
    closed_n = len(closed)
    win_rate = (wins / closed_n * 100.0) if closed_n else None

    last_finished = db.execute(
        "SELECT * FROM scans WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    last_any = db.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 1").fetchone()
    in_progress = bool(last_any and last_any["finished_at"] is None)
    last_mark_row = db.execute("SELECT MAX(last_priced_at) FROM positions").fetchone()
    last_mark = last_mark_row[0] if last_mark_row else None

    # Equity curve: mark-to-market total P&L at each open, close, and price_log time.
    events = set()
    for p in positions:
        if p["opened_at"]:
            events.add(int(p["opened_at"]))
        if p["status"] == "closed" and p["closed_at"]:
            events.add(int(p["closed_at"]))
    for (ts,) in db.execute("SELECT DISTINCT ts FROM price_log"):
        events.add(int(ts))
    logs = {}
    for r in db.execute("SELECT position_id, ts, price FROM price_log ORDER BY ts"):
        logs.setdefault(r["position_id"], []).append((int(r["ts"]), r["price"]))

    def price_at(pid, ts, fallback):
        series = logs.get(pid, [])
        last = None
        for lts, px in series:
            if lts <= ts:
                last = px
            else:
                break
        return last if last is not None else fallback

    equity = []
    for ts in sorted(events):
        rzd = 0.0
        un = 0.0
        for p in positions:
            if not p["opened_at"] or p["opened_at"] > ts:
                continue
            if p["status"] == "closed" and p["closed_at"] and p["closed_at"] <= ts:
                rzd += p["pnl_usd"] or 0.0
            else:
                px = price_at(p["id"], ts, p["entry_price"])
                pnl, _ = mark_pnl(p["qty"], px, p["size_usd"])
                un += pnl
        equity.append({
            "ts": ts,
            "ts_pt": fmt_la(ts, "%-I:%M %p"),
            "realized": rzd,
            "unrealized": un,
            "total": rzd + un,
        })
    keep = pick_labels(len(equity))
    for i, pt in enumerate(equity):
        pt["label"] = pt["ts_pt"] if i in keep else ""

    latest = None
    if last_finished:
        evs = db.execute(
            "SELECT decision, reasons FROM evaluations WHERE scan_id=?",
            (last_finished["id"],),
        ).fetchall()
        cnt = {}
        for e in evs:
            if (e["decision"] or "") == "pass":
                continue
            for r in (e["reasons"] or "").split("; "):
                if not r:
                    continue
                k = reason_key(r)
                cnt[k] = cnt.get(k, 0) + 1
        skip_reasons = [
            {"reason": k, "label": reason_label(k), "count": v}
            for k, v in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        evaluated = last_finished["evaluated"] or 0
        opened_n = last_finished["opened"] or 0
        latest = {
            "id": last_finished["id"],
            "started_at": last_finished["started_at"],
            "started_at_pt": fmt_la(last_finished["started_at"], "%b %-d, %-I:%M %p"),
            "finished_at": last_finished["finished_at"],
            "finished_at_pt": fmt_la(last_finished["finished_at"], "%-I:%M %p"),
            "candidates": last_finished["candidates"] or 0,
            "evaluated": evaluated,
            "opened": opened_n,
            "closed": last_finished["closed"] or 0,
            "skipped": max(0, evaluated - opened_n),
            "skip_reasons": skip_reasons,
            "errors": bool(last_finished["errors"]),
        }

    last_scan_started = last_any["started_at"] if last_any else None
    last_scan_finished = last_finished["finished_at"] if last_finished else None
    # Headline "last scan" is the last finished scan's end, or start if one is in progress.
    last_scan_display = (
        fmt_la(last_any["started_at"], "%-I:%M %p") + " (running)"
        if in_progress
        else (fmt_la(last_scan_finished, "%-I:%M %p") if last_scan_finished else "—")
    )

    data = {
        "paper_trading": True,
        "generated_at": t,
        "generated_at_pt": fmt_la(t, "%b %-d, %-I:%M %p"),
        "as_of_pt": fmt_la(last_mark or last_scan_finished or t, "%b %-d, %-I:%M %p"),
        "size_note": (
            f"Positions opened before {SIZE_CUTOVER_PT} were $100; later ones are $1,000."
        ),
        "slippage_pct": SLIP,
        "stop_loss_pct": STOP,
        "take_profit_pct": TP,
        "headline": {
            "total_pnl_usd": total,
            "total_pnl_display": usd_str(total),
            "realized_pnl_usd": realized,
            "realized_pnl_display": usd_str(realized),
            "unrealized_pnl_usd": unreal,
            "unrealized_pnl_display": usd_str(unreal),
            "win_rate_pct": win_rate,
            "win_rate_display": "—" if win_rate is None else f"{win_rate:.0f}%",
            "wins": wins,
            "losses": losses,
            "open_count": len(openp),
            "closed_count": closed_n,
            "position_count": len(positions),
            "last_scan_started_at": last_scan_started,
            "last_scan_finished_at": last_scan_finished,
            "last_scan_started_pt": fmt_la(last_scan_started, "%b %-d, %-I:%M %p") if last_scan_started else "—",
            "last_scan_finished_pt": fmt_la(last_scan_finished, "%-I:%M %p") if last_scan_finished else "—",
            "last_scan_display": last_scan_display,
            "last_mark_at": last_mark,
            "last_mark_pt": fmt_la(last_mark, "%-I:%M %p") if last_mark else "—",
            "scan_in_progress": in_progress,
        },
        "open_positions": open_rows,
        "closed_positions": closed_rows,
        "equity_curve": equity,
        "latest_scan": latest,
    }
    return data


def main():
    ap = argparse.ArgumentParser(description="Practice desk dashboard JSON (paper trading only).")
    ap.add_argument("--stdout", action="store_true", help="Print JSON only; do not write dashboard.json")
    args = ap.parse_args()
    db = connect()
    data = build(db)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    if not args.stdout:
        tmp = OUT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.write("\n")
        os.replace(tmp, OUT_PATH)
    print(text)


if __name__ == "__main__":
    main()
