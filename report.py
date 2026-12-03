#!/usr/bin/env python3
"""PRACTICE-ONLY morning report (last ~12h). Prints plain text and writes reports/YYYY-MM-DD.md (Los Angeles date).
Run:  python3 /workspace/practice-desk/report.py [hours]
"""
import os, sys, collections, re
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import connect, now, fmt_la, REPORT_DIR, LA

from scan import CONFIG
SLIP = CONFIG["SLIPPAGE_PCT"]
HOURS = float(sys.argv[1]) if len(sys.argv) > 1 else 12.0


def usd(x):
    return f"${x:+,.2f}"


def price(x):
    return "-" if x is None else f"{x:.3e}" if x < 0.001 else f"{x:.6f}".rstrip("0")


def link(pair):
    return f"https://dexscreener.com/solana/{pair}"


def reason_key(r):
    return re.sub(r"\(.*\)", "", r).strip()           # drop numbers so reasons group nicely


FLAG_KEYS = ("early_buy:", "early_hold:", "early_wallets:", "early_bundle", "creator_sold:",
             "top10:", "top10_helius:", "creator:", "helius:")


def trade_flags(db, mint):
    row = db.execute("""SELECT flags, helius_status, helius_top10_pct, helius_creator_pct,
                               early_buy_pct, early_wallets, early_hold_pct, creator_sold_pct
                        FROM evaluations WHERE mint=?
                        ORDER BY (helius_status='ok') DESC, (decision='pass') DESC, id DESC LIMIT 1""", (mint,)).fetchone()
    if not row:
        return ""
    skip_flags = {"helius:not_checked", "helius:unavailable", "helius:skipped_already_traded"}
    picked = []
    for f in (row["flags"] or "").replace("[", " ").replace("]", " ").replace('"', " ").split(","):
        f = f.strip()
        if f in skip_flags:
            continue
        if any(f.startswith(k) for k in FLAG_KEYS):
            if f and f not in picked:
                picked.append(f)
    return ("  [" + " ".join(picked[:8]) + "]") if picked else ""


def main():
    db = connect()
    t = now()
    since = t - int(HOURS * 3600)
    L = []
    L.append(f"PRACTICE DESK MORNING REPORT - paper trading only, no real money")
    L.append(f"Window: {fmt_la(since)} -> {fmt_la(t)} (last {HOURS:g}h)")
    L.append("")

    scans = db.execute("SELECT * FROM scans WHERE started_at>=? ORDER BY id", (since,)).fetchall()
    bad = [s for s in scans if s["errors"]]
    L.append(f"SCANS: {len(scans)} run" + (f", {len(bad)} with errors" if bad else ", no errors"))

    # distinct tokens: use each token's latest evaluation in the window
    evs = db.execute("""SELECT e.* FROM evaluations e JOIN (SELECT mint, MAX(id) mid FROM evaluations WHERE ts>=? GROUP BY mint) x
                        ON e.id=x.mid""", (since,)).fetchall()
    opened = db.execute("SELECT * FROM positions WHERE opened_at>=? ORDER BY opened_at", (since,)).fetchall()
    opened_mints = {p["mint"] for p in opened}
    prior = [e for e in evs if e["mint"] not in opened_mints and (e["reasons"] or "") == "already_traded"]
    n = len(evs)
    evs_skip = [e for e in evs if e["mint"] not in opened_mints and e not in prior]
    skipped = len(evs_skip)
    cnt = collections.Counter()
    for e in evs_skip:
        for r in (e["reasons"] or "").split("; "):
            if r:
                cnt[reason_key(r)] += 1
    L.append(f"TOKENS SCANNED: {n} distinct | paper-opened: {len(opened_mints & {e['mint'] for e in evs})} | skipped: {skipped}"
             + (f" | already held/traded earlier: {len(prior)}" if prior else ""))
    if cnt:
        L.append("Top skip reasons (a token can have several): " + "; ".join(f"{k} x{v}" for k, v in cnt.most_common(6)))
    # data gaps
    unk = collections.Counter()
    for e in evs_skip:
        for f in (e["flags"] or "").split('"'):
            if "unknown" in f:
                unk[f] += 1
    if unk:
        L.append("Data gaps ('unknown', never guessed): " + ", ".join(f"{k} x{v}" for k, v in unk.most_common(5)))
    L.append("")

    closed = db.execute("SELECT * FROM positions WHERE status='closed' AND closed_at>=? ORDER BY closed_at", (since,)).fetchall()
    L.append(f"PAPER TRADES OPENED ({len(opened)}):")
    for p in opened:
        L.append(f"  {fmt_la(p['opened_at'])}  {p['symbol']:<12} ${p['size_usd']:.0f} @ {price(p['entry_price'])}  score {p['score']:g}"
                 + trade_flags(db, p["mint"]))
    if not opened: L.append("  none")
    L.append(f"PAPER TRADES CLOSED ({len(closed)}):")
    for p in closed:
        L.append(f"  {fmt_la(p['closed_at'])}  {p['symbol']:<12} {price(p['entry_price'])} -> {price(p['exit_price'])}  "
                 f"{usd(p['pnl_usd'])} ({p['pnl_pct']:+.0f}%)  {p['exit_reason']}")
    if not closed: L.append("  none")

    openp = db.execute("SELECT * FROM positions WHERE status='open' ORDER BY opened_at").fetchall()
    L.append("")
    L.append(f"OPEN POSITIONS, marked to market ({len(openp)}):")
    unreal = 0.0
    mtm = []
    for p in openp:
        last = p["last_price"] or p["entry_price"]
        val = p["qty"] * last * (1 - SLIP / 100)     # marked net of the assumed exit slippage
        pnl = val - p["size_usd"]
        unreal += pnl
        mtm.append((p, pnl, pnl / p["size_usd"] * 100))
        L.append(f"  {p['symbol']:<12} entry {price(p['entry_price'])}  now {price(last)}  {usd(pnl)} ({pnl/p['size_usd']*100:+.0f}%)  "
                 f"priced {fmt_la(p['last_priced_at'], '%I:%M %p')}" + trade_flags(db, p["mint"]))
    if not openp: L.append("  none")

    realized_all = db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE status='closed'").fetchone()[0]
    realized_win = sum(p["pnl_usd"] for p in closed)
    total_pos = db.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    L.append("")
    L.append(f"PRACTICE P&L: realized (this window) {usd(realized_win)} | realized (all time) {usd(realized_all)} | "
             f"unrealized {usd(unreal)} | TOTAL all-time {usd(realized_all + unreal)} on {total_pos} positions")
    L.append("(entries/exits/marks include a 3% assumed slippage each side; real memecoin fills are usually worse)")

    # best / worst calls among positions touched in the window
    allp = {}
    for p in opened + closed:
        allp[p["id"]] = p
    for p in openp:
        allp[p["id"]] = p
    calls = []
    for p in allp.values():
        if p["status"] == "closed":
            calls.append((p["pnl_pct"], p, "closed: " + p["exit_reason"]))
        else:
            last = p["last_price"] or p["entry_price"]
            calls.append(((last * (1 - SLIP / 100) * p["qty"] / p["size_usd"] - 1) * 100, p, "open"))
    calls.sort(key=lambda x: -x[0])
    L.append("")
    L.append("BEST 3 CALLS:")
    for pct, p, st in calls[:3]:
        L.append(f"  {p['symbol']:<12} {pct:+.0f}%  ({st})  {link(p['pair'])}")
    if not calls: L.append("  none")
    L.append("WORST 3 CALLS:")
    for pct, p, st in (calls[::-1][:3] if len(calls) >= 6 else calls[::-1][:max(0, len(calls) - 3)]):
        L.append(f"  {p['symbol']:<12} {pct:+.0f}%  ({st})  {link(p['pair'])}")
    if not calls: L.append("  none")

    # source health
    L.append("")
    srcfail = collections.Counter()
    import json
    for s in scans:
        for k, v in (json.loads(s["source_status"] or "{}")).items():
            srcfail[k] += v.get("fail", 0)
    fails = {k: v for k, v in srcfail.items() if v}
    # always mention Helius (key never stored in source_status — only ok/fail counts)
    last = scans[-1] if scans else None
    import json as _json
    last_src = _json.loads(last["source_status"] or "{}") if last else {}
    h_ok = sum(v.get("ok", 0) for k, v in last_src.items() if k.startswith("helius:"))
    h_fail = sum(v.get("fail", 0) for k, v in last_src.items() if k.startswith("helius:"))
    no_key = "helius:unavailable" in last_src or any("no_key" in str((v or {}).get("last_error")) for k, v in last_src.items() if k.startswith("helius"))
    if no_key and h_ok == 0:
        h_note = "helius:unavailable (no key or not used) — desk fell back to public sources"
    else:
        h_note = f"helius last scan: {h_ok + h_fail} requests ({h_ok} ok, {h_fail} failed)"
    src_line = ", ".join(f"{k} failed x{v}" for k, v in fails.items()) if fails else "all sources responded"
    L.append("SOURCE HEALTH: " + src_line + " | " + h_note)
    L.append("Practice only: nothing here is advice and no real trades were made.")

    text = "\n".join(L)
    print(text)
    os.makedirs(REPORT_DIR, exist_ok=True)
    day = datetime.now(LA).strftime("%Y-%m-%d")
    with open(os.path.join(REPORT_DIR, f"{day}.md"), "w") as f:
        f.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
