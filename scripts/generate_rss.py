#!/usr/bin/env python3
"""
Generate the RSS digests (data/rss/feed_<period>.xml).

Cron job, not a web endpoint: the chat model researches a time window
via the search tool and returns a structured digest (see chat/rss.py),
which is rendered as RSS 2.0 and written to static files. Each feed
carries exactly ONE entry per period — a detailed summary with all
relevant details; the entry's guid is stable for the period, so a
regenerated feed UPDATES the entry in feed readers. The web container
serves those files at /rss/<file> — publicly on their own subdomain,
rssflenski.hendrikgoebel.de, without basic auth.

Periods (--period), each with its calendar-aligned window:

  daily     feed_daily.xml     yesterday
  weekly    feed_weekly.xml    previous calendar week (Mon–Sun)
  monthly   feed_monthly.xml   previous calendar month
  all       all three, one digest per file

Run via the `rss` compose service (Makefile target `make rss`), which
uses the chat image (mistralai + mcp + chat modules):

  make rss                          # all three feeds
  make rss ARGS="--period daily"    # one feed

Each feed has its own cron schedule (as the deploy user, after the
nightly refresh at 03:00 so it runs on fresh data; make writes PROD
mode via the .prod marker file):

  30 4 * * *   cd /opt/flenski && make rss ARGS="--period daily"   >> log/rss_cron.log 2>&1
  40 4 * * 1   cd /opt/flenski && make rss ARGS="--period weekly"  >> log/rss_cron.log 2>&1
  50 4 1 * *   cd /opt/flenski && make rss ARGS="--period monthly" >> log/rss_cron.log 2>&1

Each file is written atomically (temp file + rename), so feed readers
never see a half-written file; on failure the previous file stays and
the exit code is non-zero.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time

# The chat image places the modules (rag.py, rss.py) next to this script
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mistralai.client import Mistral
from pydantic import ValidationError

from rss import PERIODS, FEED_BASE_URL, generate_digest, render_feed

DEFAULT_OUTPUT_DIR = os.environ.get("RSS_OUTPUT_DIR", "/out")


def generate_one(period: str, output_dir: str) -> int:
    """Generate one period's digest into <output_dir>/feed_<period>.xml.
    Returns the number of Mistral tokens used."""
    started = time.perf_counter()
    try:
        digest, usage = asyncio.run(generate_digest(Mistral(), period))
    except ValidationError as err:
        logging.getLogger("flenski.rss").error(
            "digest (%s) did not match the schema: %s", period, err)
        raise SystemExit(1)
    xml = render_feed(digest, FEED_BASE_URL, period)

    output = os.path.join(os.path.abspath(output_dir),
                          f"feed_{period}.xml")
    os.makedirs(os.path.dirname(output), exist_ok=True)
    tmp = output + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(xml)
    os.replace(tmp, output)   # atomic: readers never see a partial file

    tokens = usage["prompt"] + usage["completion"]
    print(f"[{period}] RSS digest written to {output} "
          f"({len(digest.meetings)} meetings, {usage['prompt']}+"
          f"{usage['completion']} tokens, {time.perf_counter() - started:.1f}s)")
    return tokens


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate the RSS digests into static XML files.")
    parser.add_argument("--period", default="all",
                        choices=[*PERIODS, "all"],
                        help="which feed to generate (default: all)")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR,
                        help=f"output directory (default: {DEFAULT_OUTPUT_DIR})")
    args = parser.parse_args()

    if not os.environ.get("MISTRAL_API_KEY"):
        print("MISTRAL_API_KEY is not set", file=sys.stderr)
        return 1

    periods = list(PERIODS) if args.period == "all" else [args.period]
    for period in periods:
        generate_one(period, args.output_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
