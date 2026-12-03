"""Shared helpers for the practice desk (PAPER TRADING ONLY - no wallets, no keys, no real money)."""
import json, os, re, sqlite3, time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "desk.db")
REPORT_DIR = os.path.join(BASE, "reports")
LA = ZoneInfo("America/Los_Angeles")

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans(
  id INTEGER PRIMARY KEY AUTOINCREMENT, started_at INTEGER, finished_at INTEGER,
  candidates INTEGER DEFAULT 0, evaluated INTEGER DEFAULT 0, opened INTEGER DEFAULT 0,
  closed INTEGER DEFAULT 0, source_status TEXT, errors TEXT);
CREATE TABLE IF NOT EXISTS evaluations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, scan_id INTEGER, ts INTEGER, mint TEXT, symbol TEXT, name TEXT,
  pair TEXT, dex TEXT, sources TEXT, price REAL, liquidity_usd REAL, fdv REAL, mcap REAL, age_min REAL,
  vol_5m REAL, vol_1h REAL, buys_5m INTEGER, sells_5m INTEGER, buys_1h INTEGER, sells_1h INTEGER,
  mint_auth_enabled INTEGER, freeze_auth_enabled INTEGER, top10_pct REAL, creator_pct REAL,
  insider_pct REAL, lp_locked_pct REAL, rc_danger TEXT, rc_warn TEXT, rc_status TEXT,
  flags TEXT, score REAL, decision TEXT, reasons TEXT);
CREATE INDEX IF NOT EXISTS ix_eval_ts ON evaluations(ts);
CREATE INDEX IF NOT EXISTS ix_eval_mint ON evaluations(mint);
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT UNIQUE, symbol TEXT, pair TEXT, scan_id INTEGER, score REAL,
  opened_at INTEGER, entry_price REAL, size_usd REAL, qty REAL, entry_liq REAL,
  status TEXT DEFAULT 'open', closed_at INTEGER, exit_price REAL, exit_reason TEXT,
  pnl_usd REAL, pnl_pct REAL, last_price REAL, last_liq REAL, last_priced_at INTEGER,
  peak_price REAL, miss_count INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS price_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER, scan_id INTEGER, ts INTEGER, price REAL, liquidity_usd REAL, note TEXT);
CREATE TABLE IF NOT EXISTS rc_cache(mint TEXT PRIMARY KEY, ts INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS helius_cache(mint TEXT PRIMARY KEY, ts INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS helius_credit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, scan_id INTEGER, credits INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS trade_alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, event TEXT NOT NULL,
  alerted_at INTEGER, status TEXT, http_status INTEGER,
  UNIQUE(position_id, event));
"""

EVAL_NEW_COLS = [
    ("helius_status", "TEXT"),
    ("helius_top10_pct", "REAL"),
    ("helius_creator_pct", "REAL"),
    ("early_buy_pct", "REAL"),
    ("early_wallets", "INTEGER"),
    ("early_hold_pct", "REAL"),
    ("creator_sold_pct", "REAL"),
]

def connect():
    db = sqlite3.connect(DB_PATH, timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(evaluations)")}
    for col, typ in EVAL_NEW_COLS:
        if col not in have:
            db.execute(f"ALTER TABLE evaluations ADD COLUMN {col} {typ}")
    db.commit()
    import account          # accounts table, positions.account_id, control requests (lazy import: no cycle)
    account.migrate(db)
    return db

def now():
    return int(time.time())

def fmt_la(ts, fmt="%b %d %I:%M %p"):
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, LA).strftime(fmt) + " PT"

def j(x):
    return json.dumps(x, separators=(",", ":"), default=str)

WEBHOOK_SECRET_PATH = os.path.join(BASE, ".webhook_secret")

def redact(text):
    """Strip secrets (Helius key, webhook secret, Bearer tokens) from any string. Safe to print."""
    if text is None:
        return text
    s = str(text)
    for envk in ("HELIUS_API_KEY", "ROUTINE_WEBHOOK_SECRET_F22EAA26F0AE", "REVIEW_WEBHOOK_SECRET", "GITHUB_TOKEN"):
        val = os.environ.get(envk) or ""
        if val:
            s = s.replace(val, "[redacted]")
    try:
        if os.path.isfile(WEBHOOK_SECRET_PATH):
            val = open(WEBHOOK_SECRET_PATH).read().strip()
            if val:
                s = s.replace(val, "[redacted]")
    except OSError:
        pass
    s = re.sub(r'(?i)(api[_-]?key[=:])[^&\s"\']+', r'\1[redacted]', s)
    s = re.sub(r'(?i)(Authorization:\s*Bearer\s+)\S+', r'\1[redacted]', s)
    s = re.sub(r'(?i)Bearer\s+\S+', 'Bearer [redacted]', s)
    return s
