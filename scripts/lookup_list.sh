#!/usr/bin/env bash
# Location lookups for a given list of accounts, in batches, under the same limits as sweep.sh.
#   scripts/lookup_list.sh <list.tsv> [batch size] [break minutes]
# list.tsv: one account per line, "pk<TAB>username[<TAB>...]". Accounts already checked are skipped,
# so the script can be re-run after a stop. Set users.lookup_reason yourself before running.
# Keeps lookups in any rolling 24 h (in THREADS_DB) under THREADS_DAILY_LOOKUPS (default 800).
# Stops on a login wall (exit 2), repeated page failures (exit 3) or 3 failed lookups in a row (exit 4).
set -uo pipefail
cd "$(dirname "$0")/.."
PY="${THREADS_PY:-$HOME/.conda/envs/threads-scraper/bin/python}"
LIST="$1"
BATCH="${2:-100}"
BREAK_MIN="${3:-25}"
DAILY="${THREADS_DAILY_LOOKUPS:-800}"
DB="${THREADS_DB:-threads.db}"
mkdir -p logs
n=0
while true; do
  # usernames from the list that are still unchecked, in list order
  mapfile -t names < <(cut -f1 "$LIST" | while read -r pk; do
    sqlite3 "$DB" "SELECT username FROM users WHERE pk = '$pk' AND country_checked_at IS NULL"
  done | head -n "$BATCH")
  if [ "${#names[@]}" -eq 0 ]; then
    echo "### $(date -Is) list done: no unchecked accounts left in $LIST" | tee -a "logs/$(date +%F).log"; exit 0
  fi
  while true; do
    used=$(sqlite3 "$DB" "SELECT COUNT(*) FROM visits WHERE kind = 'location' AND started_at > strftime('%s','now') - 86400")
    [ "$((used + ${#names[@]}))" -le "$DAILY" ] && break
    echo "--- $(date -Is) daily budget: $used of $DAILY lookups used in the last 24 h; waiting 30 min" | tee -a "logs/$(date +%F).log"
    sleep 1800
  done
  n=$((n + 1))
  LOG="logs/$(date +%F).log"
  OUT=$(mktemp)
  echo "=== $(date -Is) list batch $n (${#names[@]} lookups)" | tee -a "$LOG"
  "$PY" -u threads_collector.py --db "$DB" location "${names[@]}" 2>&1 | tee "$OUT" >> "$LOG"
  code=${PIPESTATUS[0]}
  echo "=== $(date -Is) list batch $n exit $code" | tee -a "$LOG"
  if [ "$code" -ne 0 ]; then echo "### list stopped: exit $code" | tee -a "$LOG"; rm -f "$OUT"; exit "$code"; fi
  if grep -q "failures in a row" "$OUT"; then
    echo "### list stopped: repeated lookup failures (possible blocking)" | tee -a "$LOG"; rm -f "$OUT"; exit 4
  fi
  rm -f "$OUT"
  echo "--- break ${BREAK_MIN} min" | tee -a "$LOG"
  sleep $((BREAK_MIN * 60))
done
