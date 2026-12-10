#!/bin/sh
# Cron entry point for the regular refresh cycle: scrape the recent
# meetings, then ingest everything new. Designed to run unattended:
#
#   - The ingest takes a lock (data/ingest.lock) and refuses to start
#     while another ingest is still running, so overlapping cron runs
#     or a manual `make ingest` during a cron run are safe: this run's
#     documents are simply picked up by the next one.
#   - The scrape window overlaps the past, so documents published late
#     for a meeting are still found.
#
# Usage: cron_refresh.sh [days]   (scrape window in days, default 7)
#
# crontab (as the deploy user, nightly at 04:30):
#   30 4 * * * cd /opt/flenski && ./scripts/cron_refresh.sh >> cron.log 2>&1
set -e
cd "$(dirname "$0")/.."

DAYS="${1:-7}"
START=$(date -d "-$DAYS days" +%F)

echo "=== refresh started $(date -Is), scrape window from $START ==="
make scrape ARGS="--start $START"
make ingest
echo "=== refresh finished $(date -Is) ==="
