#!/usr/bin/env bash
# Pull the latest desk.db from the Actions desk's `data` branch into this box (read-only copy for report.py / dashboard_data.py).
set -euo pipefail
REPO="${DESK_REPO:-LebronJamesDaGoat/Grog}"
DEST="/workspace/practice-desk/desk.db"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
TOKEN="$(gh auth token)"
git clone -q --depth 1 --branch data "https://x-access-token:${TOKEN}@github.com/${REPO}.git" "$TMP/d" 2>&1 | sed "s/${TOKEN}/***/g"
python3 - "$TMP/d/desk.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1]); assert c.execute("pragma integrity_check").fetchone()[0] == "ok"
PY
rm -f "$DEST-journal" "$DEST-wal" "$DEST-shm"
cp "$TMP/d/desk.db" "$DEST"
echo "synced $(stat -c %s "$DEST") bytes from ${REPO}@data: $(cat "$TMP/d/status.json")"
python3 - <<'PY'
import sqlite3
c = sqlite3.connect("/workspace/practice-desk/desk.db")
print("scans:", c.execute("select count(*), max(id) from scans").fetchone(), "open positions:", c.execute("select count(*) from positions where status='open'").fetchone()[0])
PY
