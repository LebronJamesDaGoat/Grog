#!/usr/bin/env bash
# Reset command (PAPER TRADING ONLY): ask the GitHub Actions desk to archive the active/busted paper account
# and start the next account at $1,000 (drawdown review re-armed). The running desk polls main every ~60s and
# applies each request_id exactly once, then publishes desk.db to the `data` branch.
# Usage: ./request_reset.sh ["note"]
set -euo pipefail
REPO="${DESK_REPO:-LebronJamesDaGoat/Grog}"
NOTE="${1:-reset requested from the box}"
RID="reset-$(date -u +%Y%m%dT%H%M%SZ)"
BODY=$(printf '{"request_id":"%s","requested_at_utc":"%s","note":"%s"}\n' "$RID" "$(date -u +%FT%TZ)" "${NOTE//\"/\'}")
SHA=$(gh api "repos/$REPO/contents/control/reset_request.json?ref=main" --jq .sha 2>/dev/null || true)
ARGS=(-X PUT "repos/$REPO/contents/control/reset_request.json" -f message="paper desk reset request $RID" -f branch=main
      -f content="$(printf '%s' "$BODY" | base64 -w0)")
[ -n "$SHA" ] && ARGS+=(-f sha="$SHA")
gh api "${ARGS[@]}" --jq '.commit.sha' >/dev/null
echo "requested $RID; the desk applies it within ~1 minute of its next poll (check: sync_from_github.sh, then SELECT * FROM accounts)"
