#!/bin/sh
# Cron entry point for the regular refresh cycle: scrape the recent
# meetings, then ingest everything new, then rebuild the weekly RSS
# digest so it reflects the fresh documents. Designed to run unattended:
#
#   - The ingest takes a lock (data/ingest.lock) and refuses to start
#     while another ingest is still running, so overlapping cron runs
#     or a manual `make ingest` during a cron run are safe: this run's
#     documents are simply picked up by the next one.
#   - The scrape window overlaps the past, so documents published late
#     for a meeting are still found.
#   - The RSS digest (make rss) writes its file atomically; on failure
#     the previous feed stays in place and only the exit code shows it.
#
# Logging (log/ folder):
#   - Every run writes its full output (all steps, with exit codes) to
#     log/cron_refresh_<timestamp>.log — one file per run; only the
#     newest KEEP_RUNS files are kept, older ones are pruned.
#   - One summary line per run is appended to log/cron_refresh.log, so
#     the outcome of the last runs is visible at a glance.
#   - The pipeline scripts (scrape.py, ingest.py) additionally write
#     their own run logs (scrape_*.log, ingest_*.log) via scripts/runlog.py.
#   - Output still goes to stdout as well, so manual runs show it live;
#     no redirect in the crontab is necessary.
#
# Usage: cron_refresh.sh [days]   (scrape window in days, default 7)
#
# crontab (as the deploy user, nightly at 03:00):
#   0 3 * * * cd /opt/flenski && ./scripts/cron_refresh.sh

cd "$(dirname "$0")/.." || exit 1

DAYS="${1:-7}"
KEEP_RUNS=30

LOG_DIR=log
mkdir -p "$LOG_DIR" || exit 1
STAMP=$(date +%Y-%m-%d_%H%M%S)
RUN_LOG="$LOG_DIR/cron_refresh_${STAMP}.log"
SUMMARY_LOG="$LOG_DIR/cron_refresh.log"
STATUS_FILE="$LOG_DIR/.cron_refresh.status.$$"

# All output of the run is tee'd into $RUN_LOG. A pipeline hides the exit
# status of main(), so main() writes it to $STATUS_FILE, which is read
# after the pipeline to build the summary and set the script's exit code.
main() {
    started=$(date +%s)
    rc=0
    echo "=== refresh started $(date -Is) ==="
    echo "scrape window: $DAYS days (from $(date -d "-$DAYS days" +%F))"

    echo "--- step 1/3: scrape (make scrape) ---"
    if make scrape ARGS="--start $(date -d "-$DAYS days" +%F)"; then
        echo "--- step 1/3: scrape OK ---"
    else
        step_rc=$?
        echo "--- step 1/3: scrape FAILED (exit $step_rc) ---"
        echo "skipping the ingest (nothing new was scraped; already downloaded documents are picked up by the next run)"
        rc=1
    fi

    if [ "$rc" -eq 0 ]; then
        echo "--- step 2/3: ingest (make ingest) ---"
        if make ingest; then
            echo "--- step 2/3: ingest OK ---"
        else
            step_rc=$?
            echo "--- step 2/3: ingest FAILED (exit $step_rc) ---"
            rc=1
        fi
    fi

    if [ "$rc" -eq 0 ]; then
        echo "--- step 3/3: RSS digest (make rss) ---"
        if make rss; then
            echo "--- step 3/3: RSS digest OK ---"
        else
            step_rc=$?
            echo "--- step 3/3: RSS digest FAILED (exit $step_rc; the previous feed file stays in place) ---"
            rc=1
        fi
    fi

    echo "$rc" > "$STATUS_FILE"
    echo "=== refresh finished $(date -Is) after $(( $(date +%s) - started ))s, exit $rc ==="
}

main 2>&1 | tee "$RUN_LOG"
rc=$(cat "$STATUS_FILE" 2>/dev/null)
rm -f "$STATUS_FILE"
[ -n "$rc" ] || rc=99   # no status file: the run was killed mid-way

if [ "$rc" -eq 0 ]; then outcome="ok"; else outcome="FAILED"; fi
echo "$(date -Is) run $STAMP: $outcome (exit $rc, log: $RUN_LOG)" >> "$SUMMARY_LOG"

# Prune: keep only the newest $KEEP_RUNS run logs
ls -1t "$LOG_DIR"/cron_refresh_*.log 2>/dev/null | tail -n +$((KEEP_RUNS + 1)) | while read -r old; do
    rm -f "$old"
done

exit "$rc"
