#!/usr/bin/env python3
"""
Generate the RSS digests (data/rss/feed_<period>.xml plus, for the other
publish languages, data/rss/feed_<period>_<language>.xml).

Cron job, not a web endpoint — and a THIN CLIENT of the API: all LLM
work (digest research with the chat model over the search, and the
translations into the publish languages) happens on the API side via
POST /digest (see api/digest.py). This script only requests the
digests, renders them as RSS 2.0 and writes the static files — it
never talks to Mistral itself, so no feed or website view consumes
translation tokens: every language is already stored as a feed file.

Each feed carries exactly ONE entry per period — a detailed summary
with all relevant details; the entry's guid is stable for the period,
so a regenerated feed UPDATES the entry in feed readers. The web
container serves those files at /rss/<file> — publicly on their own
subdomain, rssflenski.hendrikgoebel.de, without basic auth.

Periods (--period), each with its calendar-aligned window (computed by
the API; explicit --start/--end are not needed for regular runs):

  daily     feed_daily.xml     yesterday
  weekly    feed_weekly.xml    previous calendar week (Mon–Sun)
  monthly   feed_monthly.xml   previous calendar month
  all       all three, one digest per file

Publish languages (--language): de (German research original), da, en,
fr (translations of it — all languages report the same facts; identity
fields like dates, source URLs and committee names come from the German
original). 'all' (the default, and what the cron jobs run) publishes
every language. German keeps the bare file names; the translations
carry a language suffix.

Backfill (--backfill): archive entries that predate their language
variants (or were generated with a single --language) are re-requested
from the API for their original window and re-archived in ALL languages,
so every stored digest exists in every publish language. The public
feed files are not touched.

Run via the `rss` compose service (Makefile target `make rss`):

  make rss                          # all three feeds, all languages
  make rss ARGS="--period daily"    # one feed
  make rss ARGS="--backfill"       # fill missing archive languages

Each feed has its own cron schedule (as the deploy user, after the
nightly refresh at 03:00; make writes PROD mode via the .prod marker
file):

  30 4 * * *   cd /opt/flenski && make rss ARGS="--period daily"   >> log/rss_cron.log 2>&1
  40 4 * * 1   cd /opt/flenski && make rss ARGS="--period weekly"  >> log/rss_cron.log 2>&1
  50 4 1 * *   cd /opt/flenski && make rss ARGS="--period monthly" >> log/rss_cron.log 2>&1

Each file is written atomically (temp file + rename), so feed readers
never see a half-written file; on failure the previous file stays and
the exit code is non-zero.

Every generated digest is ALSO stored in an archive (archive/<period>/
[<language>/]<period>-<period_start>.xml plus a shared
archive/index.json, newest first) so the FlensInfo PWA can offer older
periods in its "go back in time" selection; the feed files themselves
keep carrying only the latest digest, as RSS readers expect.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from email.utils import format_datetime
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

# The API does the LLM work; this job only needs its internal URL and,
# when the API requires one, the digest bearer token (MCP_AUTH_TOKEN).
API_URL = os.environ.get("API_URL", "http://api:8000")
AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "")

# Public URL of the feed: served as a static file by the web container,
# publicly on its own subdomain (see deploy/nginx-rssflenski.conf).
FEED_BASE_URL = os.environ.get(
    "FEED_BASE_URL", "https://rssflenski.hendrikgoebel.de")

DEFAULT_OUTPUT_DIR = os.environ.get("RSS_OUTPUT_DIR", "/out")

# Directory (relative to the output dir) holding one stored copy of
# every generated digest so FlensInfo can offer older periods:
#   archive/<period>/<period>-<period_start>.xml           German (legacy)
#   archive/<period>/<lang>/<period>-<period_start>.xml    translations
#   archive/index.json                                      index (newest first)
# Both are served by the news container under /rss/archive/. The index
# entries carry a `files` map (language -> archive path); the legacy
# `file` key keeps pointing at the German copy for older consumers.
ARCHIVE_DIR = "archive"

BERLIN = ZoneInfo("Europe/Berlin")

# Publish languages (must match api/digest.py LANGUAGES). The rendering
# metadata lives here because this script renders the feeds:
# `name` is the label shown in the UI chooser, `rss_tag` goes into the
# feed's <language> element; an empty `on_date` renders the meeting
# heading as "committee date" (languages that need no preposition).
LANGUAGES: dict[str, dict] = {
    "de": {"name": "Deutsch", "rss_tag": "de-DE",
           "on_date": "am",
           "channel_description": (
               "Sitzungen, Themen, Anträge und Beschlüsse – automatisch "
               "recherchiert von Flenski, dem KI-Assistenten für die "
               "Flensburger Stadtpolitik.")},
    "da": {"name": "Dansk", "rss_tag": "da-DK",
           "on_date": "d.",
           "channel_description": (
               "Møder, emner, beslutningsforslag og beslutninger – "
               "automatisk undersøgt af Flenski, AI-assistenten for "
               "Flensborgs kommunalpolitik.")},
    "en": {"name": "English", "rss_tag": "en-GB",
           "on_date": "on",
           "channel_description": (
               "Meetings, topics, motions and decisions — automatically "
               "researched by Flenski, the AI assistant for Flensburg "
               "city politics.")},
    "fr": {"name": "Français", "rss_tag": "fr-FR",
           "on_date": "le",
           "channel_description": (
               "Séances, sujets, motions et décisions — recherchés "
               "automatiquement par Flenski, l'assistant IA de la "
               "politique municipale de Flensburg.")},
    "ar": {"name": "العربية", "rss_tag": "ar",
           "on_date": "",
           "channel_description": (
               "الجلسات والمواضيع والطلبات والقرارات — يجري البحث عنها "
               "تلقائيًا فلنسكي، المساعد الذكي للسياسة المحلية في "
               "فلنسبورغ.")},
    "uk": {"name": "Українська", "rss_tag": "uk-UA",
           "on_date": "",
           "channel_description": (
               "Засідання, теми, пропозиції та рішення — автоматично "
               "досліджує Фленскі, ШІ-асистент міської політики "
               "Фленсбурга.")},
}

# Display name of each period per language (feed/entry titles, the
# FlensInfo headings use their own copy of these labels)
PERIOD_LABELS: dict[str, dict[str, str]] = {
    "daily": {"de": "Tagesrückblick",
              "da": "Dagens tilbageblik",
              "en": "Daily digest",
              "fr": "Résumé quotidien",
              "ar": "استعراض يومي",
              "uk": "Щоденний огляд"},
    "weekly": {"de": "Wochenrückblick",
               "da": "Ugens tilbageblik",
               "en": "Weekly digest",
               "fr": "Résumé hebdomadaire",
               "ar": "استعراض أسبوعي",
               "uk": "Тижневий огляд"},
    "monthly": {"de": "Monatsrückblick",
                "da": "Månedens tilbageblik",
                "en": "Monthly digest",
                "fr": "Résumé mensuel",
                "ar": "استعراض شهري",
                "uk": "Місячний огляд"},
}

# "… aus dem Ratsinformationssystem Flensburg" (channel title suffix)
_CHANNEL_TITLE_SUFFIX = {
    "de": "aus dem Ratsinformationssystem Flensburg",
    "da": "fra Flensburgs rådsinformationssystem",
    "en": "from the Flensburg council information system",
    "fr": "du système d'information du conseil de Flensburg",
    "ar": "من نظام معلومات مجلس مدينة فلنسبورغ",
    "uk": "з системи інформації ради міста Фленсбург",
}

# List section headings inside an entry (Themen/Anträge/Beschlüsse)
SECTION_HEADINGS = {
    "de": ("Themen", "Anträge", "Beschlüsse"),
    "da": ("Emner", "Beslutningsforslag", "Beslutninger"),
    "en": ("Topics", "Motions", "Decisions"),
    "fr": ("Sujets", "Motions", "Décisions"),
    "ar": ("المواضيع", "الطلبات", "القرارات"),
    "uk": ("Теми", "Пропозиції", "Рішення"),
}

PERIODS = ["daily", "weekly", "monthly"]

log = logging.getLogger("flenski.rss")


# ---------------------------------------------------------------------------
# API client: POST /digest does the research and the translations
# ---------------------------------------------------------------------------

def request_digests(period: str, languages: list[str],
                    start: str | None = None,
                    end: str | None = None) -> dict:
    """Request the digests of a window from the API (all LLM work
    happens there). Returns the parsed response:
    {period, start, end, languages, digests: {lang: digest}, usage}.
    Raises OSError/ValueError on connection/HTTP/JSON problems."""
    body: dict = {"period": period, "languages": languages}
    if start and end:
        body["start"] = start
        body["end"] = end
    headers = {"Content-Type": "application/json"}
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
    req = urllib.request.Request(
        API_URL.rstrip("/") + "/digest",
        data=json.dumps(body).encode(), method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.load(resp)


# ---------------------------------------------------------------------------
# RSS 2.0 rendering (plain dicts as returned by the API)
# ---------------------------------------------------------------------------

# Markdown-style links in the model's summary ([text](url)) become real
# HTML links. Applied AFTER escaping, so the injected <a> tags stay
# intact while the surrounding text is safe. Bracket characters are
# not escaped by xml.sax.saxutils.escape, so the pattern survives.
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")

# Markdown bold (**text**) becomes <strong>
_MD_BOLD = re.compile(r"\*\*([^\*\n]+)\*\*")


def _summary_html(summary: str) -> str:
    """The digest summary as HTML: bullet lines ('- ' / '* ') become a
    <ul> list, other lines form paragraphs (blank-line separated), and
    markdown-style links become <a> tags. The research prompt asks for
    bullet lists whenever something is enumerated."""
    if not summary:
        return ""
    text = escape(summary)
    text = _MD_BOLD.sub(r"<strong>\1</strong>", text)
    text = _MD_LINK.sub(
        r'<a href="\2" target="_blank" rel="noopener">\1</a>', text)

    html: list[str] = []
    paragraph: list[str] = []
    items: list[str] = []

    def close_paragraph() -> None:
        if paragraph:
            html.append("<p>" + " ".join(paragraph) + "</p>")
            paragraph.clear()

    def close_list() -> None:
        if items:
            html.append("<ul>"
                        + "".join(f"<li>{item}</li>" for item in items)
                        + "</ul>")
            items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            close_paragraph()
            close_list()
        elif stripped.startswith(("- ", "* ")):
            close_paragraph()
            items.append(stripped[2:].strip())
        else:
            close_list()
            paragraph.append(stripped)
    close_paragraph()
    close_list()
    return "".join(html)


def _ul(heading: str, li_items: list[str]) -> str:
    """Heading + bullet list. `li_items` must already be safe,
    fully-rendered '<li>…</li>' strings (use _li_detail/_link +
    escape on raw text first)."""
    if not li_items:
        return ""
    return f"<h4>{escape(heading)}</h4><ul>{''.join(li_items)}</ul>"


def _detail_html(text: str) -> tuple[bool, str]:
    """A motion's decision or a decision's result. Returns
    (is_block, html): short texts (a few words like 'angenommen') stay
    inline after "title — "; long texts the model copied verbatim from
    the source document keep their structure instead of becoming one
    inline blob ('- ' bullet lines become a nested list, other lines
    are separated by <br>) and must be rendered as block content after
    the title."""
    if not text:
        return False, ""
    txt = escape(text)
    txt = _MD_BOLD.sub(r"<strong>\1</strong>", txt)
    txt = _MD_LINK.sub(
        r'<a href="\2" target="_blank" rel="noopener">\1</a>', txt)
    lines = [line.strip() for line in txt.splitlines() if line.strip()]
    if len(lines) <= 1 and len(txt) <= 160:
        return False, txt   # short: stays inline after "title — "
    blocks: list[str] = []
    text_buf: list[str] = []
    bullets: list[str] = []

    def flush_text() -> None:
        if text_buf:
            blocks.append("<br>".join(text_buf))
            text_buf.clear()

    def flush_bullets() -> None:
        if bullets:
            blocks.append("<ul>"
                          + "".join(f"<li>{b}</li>" for b in bullets)
                          + "</ul>")
            bullets.clear()

    for line in lines:
        if line.startswith(("- ", "* ")):
            flush_text()
            bullets.append(line[2:].strip())
        else:
            flush_bullets()
            text_buf.append(line)
    flush_text()
    flush_bullets()
    return True, "".join(blocks)


def _li_detail(title_html: str, detail: str) -> str:
    """<li> for a motion/decision: linked title, then the detail —
    inline when short ("— angenommen"), as structured block content
    (new lines, nested lists) when the model returned a long text."""
    is_block, detail_html = _detail_html(detail)
    if not detail_html:
        return f"<li>{title_html}</li>"
    if is_block:
        return f"<li>{title_html}:<br>{detail_html}</li>"
    return f"<li>{title_html} — {detail_html}</li>"


def _link(text: str, url: str | None) -> str:
    """Escaped text, as a link to the source document if one is known.
    Links open in a new tab (the feed is read in FlensInfo; losing the
    reading position to a navigation is annoying)."""
    text = escape(text)
    if not url:
        return text
    return (f'<a href="{escape(url)}" target="_blank" '
            f'rel="noopener">{text}</a>')


# Procedural agenda items that appear in the meeting minutes of every
# sitting but are no content — never listed as a topic, even when the
# model puts them into the digest (prompt forbids them too; this is
# the safety net).
_PROCEDURAL_TOPICS = {
    "bestätigung der tagesordnung",
    "bestätigung des protokolls",
    "begrüßung",
    "feststellung der beschlussfähigkeit",
    "tagesordnung",
    "top: tagesordnung",
}


def _is_procedural_topic(title: str) -> bool:
    normalized = title.strip().lower().rstrip(".:")
    return (
        normalized in _PROCEDURAL_TOPICS
        or normalized.startswith("bestätigung der tagesordnung")
    )


def meeting_section(meeting: dict, language: str = "de") -> str:
    """One meeting as an HTML section inside the feed entry: heading
    (with a link to the source document if known) and the meeting's
    topics, motions and decisions as lists. Titles of motions and
    decisions link to their source documents when the digest carries
    a URL for them. Section headings are localized (`language` is a
    LANGUAGES key)."""
    on_date = LANGUAGES.get(language, LANGUAGES["de"])["on_date"]
    date_str = meeting.get("date") or ""
    # Empty on_date (ar/uk need no preposition): "committee date"
    heading = escape(meeting.get("committee") or "") + \
        ((f" {on_date} " if on_date else " ") + escape(date_str)
         if date_str else "")
    if meeting.get("source_url"):
        heading = (f'<a href="{escape(meeting["source_url"])}" '
                   f'target="_blank" rel="noopener">{heading}</a>')
    # What the meeting was about, in 1-3 sentences, before the lists
    meeting_summary = escape(meeting.get("summary") or "").strip()
    parts = []
    if meeting_summary:
        parts.append(f"<p>{meeting_summary}</p>")

    # Entries without a title would render as empty bullets — drop them
    topics = [t for t in meeting.get("topics", [])
              if t.get("title") and t["title"].strip()
              and not _is_procedural_topic(t["title"])]
    motions = [m for m in meeting.get("motions", [])
               if m.get("title") and m["title"].strip()]
    decisions = [d for d in meeting.get("decisions", [])
                 if d.get("title") and d["title"].strip()]

    topics_label, motions_label, decisions_label = \
        SECTION_HEADINGS.get(language, SECTION_HEADINGS["de"])

    # every topic links to its source document; without a topic URL
    # the meeting's document is the best available source.
    parts.append(_ul(topics_label, [
        f"<li>{_link(t['title'], t.get('source_url') or meeting.get('source_url'))}</li>"
        for t in topics
    ]))
    parts.append(_ul(motions_label, [
        _li_detail(_link(m["title"], m.get("source_url")),
                   m.get("decision"))
        for m in motions
    ]))
    parts.append(_ul(decisions_label, [
        _li_detail(_link(d["title"], d.get("source_url")),
                   d.get("result"))
        for d in decisions
    ]))
    sections = "".join(parts)
    if not sections:
        return ""
    return f"<h3>{heading}</h3>{sections}"


def render_feed(digest: dict, base_url: str,
                period: str = "weekly",
                language: str = "de") -> str:
    """RSS 2.0 XML with EXACTLY ONE entry per period: the detailed
    summary plus the structured details of every meeting, all in the
    entry's description. The guid is stable for the period, so a
    regenerated feed UPDATES the existing entry in feed readers (new
    pubDate/lastBuildDate) instead of adding a duplicate. `language`
    (a LANGUAGES key) localizes the channel and section headings; the
    digest content itself comes from the API already in that
    language."""
    meta = LANGUAGES.get(language, LANGUAGES["de"])
    label = PERIOD_LABELS[period][language]
    title_suffix = _CHANNEL_TITLE_SUFFIX.get(language,
                                              _CHANNEL_TITLE_SUFFIX["de"])
    built_at = datetime.now(BERLIN)
    # The feed's own public URL, e.g.
    # https://rssflenski.hendrikgoebel.de/weekly.xml (see deploy/
    # nginx-rssflenski.conf) — used for the channel and the entry.
    feed_url = escape(base_url.rstrip("/") + f"/{period}.xml")
    period_range = f"{escape(digest['period_start'])} – {escape(digest['period_end'])}"

    # Entry content: the (long) summary — one <p> per paragraph — then
    # one section per meeting (newest first) with topics, motions and
    # decisions. The HTML goes into the XML inside a CDATA section
    # (standard RSS practice for HTML descriptions, and it keeps the
    # already-escaped text intact); `]]>` cannot occur because every
    # `>` in text position is escaped.
    description = _summary_html(digest.get("summary") or "")
    meetings = sorted(digest.get("meetings", []),
                      key=lambda m: m.get("date") or "", reverse=True)
    for meeting in meetings:
        description += meeting_section(meeting, language)

    guid = f"flenski-{period}-{escape(digest['period_start'])}"
    if language != "de":
        guid += f"-{language}"

    items = (
        "    <item>\n"
        f"      <title>{label}: {period_range}</title>\n"
        f"      <link>{feed_url}</link>\n"
        f"      <description><![CDATA[{description}]]></description>\n"
        f"      <guid isPermaLink=\"false\">{guid}</guid>\n"
        f"      <pubDate>{format_datetime(built_at)}</pubDate>\n"
        "    </item>\n"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>Flenski – {label} {title_suffix}</title>\n"
        f"    <link>{feed_url}</link>\n"
        f"    <description>{escape(meta['channel_description'])}"
        "</description>\n"
        f"    <language>{meta['rss_tag']}</language>\n"
        "    <generator>Flenski</generator>\n"
        f"    <lastBuildDate>{format_datetime(built_at)}</lastBuildDate>\n"
        f"{items}"
        "  </channel>\n"
        "</rss>\n"
    )


# ---------------------------------------------------------------------------
# Output files and archive (index.json is FlensInfo' time navigation)
# ---------------------------------------------------------------------------

def archive_digest(output_dir: str, period: str, digest: dict, xml: str,
                   language: str) -> str:
    """Store the generated digest in the archive and update the index.

    The current feed file keeps carrying only the LATEST digest — RSS
    readers see one updatable entry per period, as before. The
    archive instead keeps every generated digest forever (regenerating
    the same period overwrites its entry, keyed by period_start),
    which is what lets the FlensInfo PWA offer a "go back in time"
    selection. `language` selects the copy's subdirectory: German
    stays at the legacy path (archive/<period>/…, for compatibility
    with the index entries already on the server), translations go to
    archive/<period>/<language>/… The index entry carries a `files`
    map (language -> path) next to the legacy German `file` key, so
    FlensInfo can pick its language with a German fallback. Both the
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
    name = f"{period}-{digest['period_start']}.xml"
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
            log.warning("archive index unreadable, rebuilding it")
            index = {}
    entries = {entry["start"]: entry
               for entry in index.get(period, []) if "start" in entry}
    entry = entries.get(digest["period_start"], {
        "start": digest["period_start"],
        "end": digest["period_end"],
    })
    entry["start"] = digest["period_start"]
    entry["end"] = digest["period_end"]
    entry.setdefault("generated_at",
                    datetime.now(BERLIN).isoformat(timespec="seconds"))
    files = entry.setdefault("files", {})
    files[language] = rel_path
    if language == "de":
        entry["file"] = rel_path    # legacy key: German copy
        files.setdefault("de", rel_path)
    entries[digest["period_start"]] = entry
    index[period] = sorted(entries.values(),
                           key=lambda entry: entry["start"], reverse=True)
    tmp = index_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, index_path)
    return stored


# ---------------------------------------------------------------------------
# Generation modes
# ---------------------------------------------------------------------------

def generate_one(period: str, output_dir: str, languages: list[str]) -> int:
    """Generate one period's digest via the API into
    <output_dir>/feed_<period>.xml (German) plus
    feed_<period>_<language>.xml for every other requested language,
    and archive all of them. Returns the number of Mistral tokens the
    API used (research + translations)."""
    started = time.perf_counter()
    try:
        response = request_digests(period, languages)
    except (OSError, ValueError) as err:
        log.error("API digest request failed (API at %s): %s", API_URL, err)
        raise SystemExit(1)
    digests: dict[str, dict] = response["digests"]
    usage: dict = response.get("usage", {})
    tokens = usage.get("prompt", 0) + usage.get("completion", 0)
    print(f"[{period}] digest from the API ({len(digests)} languages, "
          f"{tokens} tokens)")

    for language in response["languages"]:
        if language not in digests:
            continue
        xml = render_feed(digest=digests[language], base_url=FEED_BASE_URL,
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

        # Keep a copy in the archive (basis for the FlensInfo history view)
        archived = archive_digest(output_dir, period, digests[language],
                                  xml, language)
        print(f"[{period}/{language}] written to {output}, "
              f"archived to {archived}")

    print(f"[{period}] done ({time.perf_counter() - started:.1f}s)")
    return tokens


def backfill(output_dir: str) -> int:
    """Re-archive every archive entry that is missing publish
    languages: its original window is requested from the API (research
    + translations, all languages for a consistent snapshot) and ALL
    language copies are (re-)written to the archive. The public feed
    files are not touched. Returns the number of re-archived entries."""
    index_path = os.path.join(os.path.abspath(output_dir), ARCHIVE_DIR,
                              "index.json")
    if not os.path.exists(index_path):
        print("no archive yet — nothing to backfill")
        return 0
    with open(index_path, encoding="utf-8") as fh:
        index = json.load(fh)

    done = failed = 0
    for period, entries in index.items():
        for entry in entries:
            missing = [lang for lang in LANGUAGES
                       if lang not in (entry.get("files") or {})]
            if not missing:
                continue
            print(f"[{period}] backfilling {entry['start']} "
                  f"(missing: {', '.join(missing)})")
            try:
                response = request_digests(period, list(LANGUAGES),
                                           start=entry["start"],
                                           end=entry["end"])
            except (OSError, ValueError) as err:
                log.error("API digest request failed for %s %s: %s",
                          period, entry["start"], err)
                failed += 1
                continue
            for language, digest in response["digests"].items():
                xml = render_feed(digest=digest, base_url=FEED_BASE_URL,
                                  period=period, language=language)
                archive_digest(output_dir, period, digest, xml, language)
            done += 1
    print(f"backfill complete: {done} entr{'y' if done == 1 else 'ies'} "
          f"re-archived in all languages"
          + (f", {failed} failed" if failed else ""))
    return failed


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate the RSS digests into static XML files "
                    "(LLM work done by the API's POST /digest).")
    parser.add_argument("--period", default="all", choices=[*PERIODS, "all"],
                        help="which feed to generate (default: all)")
    parser.add_argument("--language", default="all",
                        choices=[*LANGUAGES, "all"],
                        help="publish languages (default: all — German "
                             "research plus translations)")
    parser.add_argument("--backfill", action="store_true",
                        help="re-archive entries that are missing publish "
                             "languages (all languages, no feed files)")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR,
                        help=f"output directory (default: {DEFAULT_OUTPUT_DIR})")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    if args.backfill:
        return 1 if backfill(args.output_dir) else 0

    periods = list(PERIODS) if args.period == "all" else [args.period]
    languages = list(LANGUAGES) if args.language == "all" \
        else [args.language]
    status = 0
    for period in periods:
        try:
            generate_one(period, args.output_dir, languages)
        except SystemExit as err:
            print(str(err), file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
