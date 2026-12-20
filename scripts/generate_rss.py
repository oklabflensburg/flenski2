#!/usr/bin/env python3
"""
Generate the RSS digests (data/rss/feed_<period>.xml plus, for the
other publish languages, data/rss/feed_<period>_<language>.xml).

Cron job, not a web endpoint: the chat model researches a time window
via the search tool and returns a structured digest in German (see
chat/rss.py), which is then translated into the other publish
languages (Dansk, English, Français; one structured-output model call
each, identity fields like dates and source URLs restored from the
German original) and rendered as RSS 2.0 into static files. Each feed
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

Every generated digest is ALSO stored in an archive (archive/<period>/
<period>-<period_start>.xml plus a shared archive/index.json, newest
first) so the FlensNews PWA can offer older periods in its "go back in
time" selection; the feed files themselves keep carrying only the
latest digest, as RSS readers expect.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime

# The chat image places the modules (rag.py, rss.py) next to this script
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mistralai.client import Mistral
from pydantic import ValidationError

from rss import (BERLIN, LANGUAGES, PERIODS, FEED_BASE_URL,
                 generate_digest, render_feed, translate_digest)

DEFAULT_OUTPUT_DIR = os.environ.get("RSS_OUTPUT_DIR", "/out")

# Directory (relative to the output dir) holding one stored copy of
# every generated digest so FlensNews can offer older periods:
#   archive/<period>/<period>-<period_start>.xml           German (legacy)
#   archive/<period>/<lang>/<period>-<period_start>.xml    translations
#   archive/index.json                                      index (newest first)
# Both are served by the news container under /rss/archive/. The index
# entries carry a `files` map (language -> archive path); the legacy
# `file` key keeps pointing at the German copy for older consumers.
ARCHIVE_DIR = "archive"


def archive_digest(output_dir: str, period: str, digest, xml: str,
                   language: str) -> str:
    """Store the generated digest in the archive and update the index.

    The current feed file keeps carrying only the LATEST digest — RSS
    readers see one updatable entry per period, as before. The
    archive instead keeps every generated digest forever (regenerating
    the same period overwrites its entry, keyed by period_start),
    which is what lets the FlensNews PWA offer a "go back in time"
    selection. `language` selects the copy's subdirectory: German
    stays at the legacy path (archive/<period>/…, for compatibility
    with the index entries already on the server), translations go to
    archive/<period>/<language>/… The index entry carries a `files`
    map (language -> path) next to the legacy German `file` key, so
    FlensNews can pick its language with a German fallback. Both the
    stored XML and the index are written atomically (temp file +
    rename)."""
    archive_root = os.path.join(os.path.abspath(output_dir), ARCHIVE_DIR)
    if language == "de":
        rel_dir = os.path.join(ARCHIVE_DIR, period)
    else:
        rel_dir = os.path.join(ARCHIVE_DIR, period, language)
    period_dir = os.path.join(os.path.abspath(output_dir), rel_dir)
    os.makedirs(period_dir, exist_ok=True)

    # Stored copy of this digest's feed, keyed by its window start
    name = f"{period}-{digest.period_start}.xml"
    rel_path = f"{rel_dir}/{name}"
    stored = os.path.join(period_dir, name)
    tmp = stored + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(xml)
    os.replace(tmp, stored)

    # Shared index over all periods, newest first
    index_path = os.path.join(archive_root, "index.json")
    index: dict = {}
    if os.path.exists(index_path):
        try:
            with open(index_path, encoding="utf-8") as fh:
                index = json.load(fh)
        except (json.JSONDecodeError, OSError):
            logging.getLogger("flenski.rss").warning(
                "archive index unreadable, rebuilding it")
            index = {}
    entries = {entry["start"]: entry
               for entry in index.get(period, []) if "start" in entry}
    entry = entries.get(digest.period_start, {
        "start": digest.period_start,
        "end": digest.period_end,
    })
    entry["start"] = digest.period_start
    entry["end"] = digest.period_end
    entry.setdefault("generated_at",
                    datetime.now(BERLIN).isoformat(timespec="seconds"))
    files = entry.setdefault("files", {})
    files[language] = rel_path
    if language == "de":
        entry["file"] = rel_path    # legacy key: German copy
        files.setdefault("de", rel_path)
    entries[digest.period_start] = entry
    index[period] = sorted(entries.values(),
                           key=lambda entry: entry["start"], reverse=True)
    tmp = index_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, index_path)
    return stored


async def _generate_one(client: Mistral, period: str, output_dir: str,
                        languages: list[str]) -> int:
    """Generate one period's digest into <output_dir>/feed_<period>.xml
    (German) plus feed_<period>_<language>.xml for every other
    requested language, and archive all of them — inside ONE event
    loop (the Mistral client's connection pool is loop-bound). Returns
    the number of Mistral tokens used."""
    started = time.perf_counter()
    try:
        digest, usage = await generate_digest(client, period)
    except ValidationError as err:
        logging.getLogger("flenski.rss").error(
            "digest (%s) did not match the schema: %s", period, err)
        raise SystemExit(1)

    tokens = usage["prompt"] + usage["completion"]
    print(f"[{period}] RSS digest ({len(digest.meetings)} meetings, "
          f"{usage['prompt']}+{usage['completion']} tokens)")

    # Translations of the researched German digest, one per language.
    # Identity fields (dates, source URLs, committee names) are
    # restored onto each translation, so all languages report the
    # same facts.
    digests: list[tuple[str, object, dict[str, int]]] = \
        [("de", digest, {"prompt": 0, "completion": 0})]
    for language in languages:
        if language == "de":
            continue
        try:
            translated, t_usage = await translate_digest(client, digest,
                                                         language)
        except ValidationError as err:
            logging.getLogger("flenski.rss").error(
                "digest (%s, %s) did not match the schema: %s",
                period, language, err)
            raise SystemExit(1)
        tokens += t_usage["prompt"] + t_usage["completion"]
        digests.append((language, translated, t_usage))

    for language, translated, _t_usage in digests:
        xml = render_feed(digest=translated, base_url=FEED_BASE_URL,
                          period=period, language=language)

        # German keeps the bare name (existing subscribers' URLs);
        # translations carry the language suffix.
        base = f"feed_{period}" if language == "de" \
            else f"feed_{period}_{language}"
        output = os.path.join(os.path.abspath(output_dir), f"{base}.xml")
        os.makedirs(os.path.dirname(output), exist_ok=True)
        tmp = output + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(xml)
        os.replace(tmp, output)   # atomic: readers never see a partial file

        # Keep a copy in the archive (basis for the FlensNews history view)
        archived = archive_digest(output_dir, period, translated, xml,
                                  language)
        print(f"[{period}/{language}] written to {output}, "
              f"archived to {archived}")

    print(f"[{period}] done ({tokens} tokens, "
          f"{time.perf_counter() - started:.1f}s)")
    return tokens


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate the RSS digests into static XML files.")
    parser.add_argument("--period", default="all",
                        choices=[*PERIODS, "all"],
                        help="which feed to generate (default: all)")
    parser.add_argument("--language", default="all",
                        choices=[*LANGUAGES, "all"],
                        help="publish languages (default: all — German "
                             "research plus da/en/fr translations)")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR,
                        help=f"output directory (default: {DEFAULT_OUTPUT_DIR})")
    args = parser.parse_args()

    if not os.environ.get("MISTRAL_API_KEY"):
        print("MISTRAL_API_KEY is not set", file=sys.stderr)
        return 1

    periods = list(PERIODS) if args.period == "all" else [args.period]
    languages = list(LANGUAGES) if args.language == "all" \
        else [args.language]
    client = Mistral()
    for period in periods:
        asyncio.run(_generate_one(client, period, args.output_dir,
                                  languages))
    return 0


if __name__ == "__main__":
    sys.exit(main())
