#!/usr/bin/env python3
"""
Scraper for https://ratsinfo.flensburg.de/termine

Fetches the council meeting calendar (SD.NET RIM), retrieves the detail
page (agenda / "tops") for every meeting and collects all linked PDF
documents together with their metadata. Result: data/documents.json

Usage:
  python3 scrape.py [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--out file.json]

Defaults: the current month (first to last day).

Dependencies: BeautifulSoup (pip install beautifulsoup4).
HTTP uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

from bs4 import BeautifulSoup

import scripts.runlog as runlog

BASE_URL = "https://ratsinfo.flensburg.de"
CALENDAR_PAGE = BASE_URL + "/termine"
EVENTS_URL = BASE_URL + "/termine/json/Sitzungstermine/"
USER_AGENT = "FlensburgRatsinfoScraper/1.0 (+local analysis)"
TIMEZONE = dt.timezone(dt.timedelta(hours=1))  # Europe/Berlin (CET; sufficient here)

# Labels of the header table on the meeting detail page (German page content)
HEADER_LABELS = {
    "Sitzung": "session",
    "Termin": "date_text",
    "Ort": "location",
    "Einladung": "invitation",
    "Niederschriften": "minutes",
    "Einwendungsvermerke": "objection_notes",
    "Sitzungspaket": "session_package",
}

# Map (substring in title/filename) -> document type label
DOC_TYPE_MAP = [
    ("sitzungspaket", "session package"),
    ("einladung", "invitation"),
    ("tagesordnung", "agenda"),
    ("niederschrift", "minutes"),
    ("protokoll", "protocol"),
    ("beschlusstext", "resolution text"),
    ("beschlussvorlage", "resolution draft"),
    ("vorlage", "motion"),
    ("infotext", "info text"),
    ("einwendung", "objection note"),
    ("bekanntmachung", "announcement"),
    ("antrag", "motion"),
    ("ergänzung", "supplement"),
    ("ergaenzung", "supplement"),
    ("nachtrag", "amendment"),
]


# ---------------------------------------------------------------------------
# HTTP client (standard library, cookie session)
# ---------------------------------------------------------------------------
class HttpClient:
    def __init__(self) -> None:
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def get(self, url: str, headers: dict[str, str] | None = None) -> tuple[str, int]:
        """Send a GET request, return (body, HTTP status code)."""
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            **(headers or {}),
        })
        try:
            with self.opener.open(req, timeout=60) as resp:
                return resp.read().decode("utf-8", errors="replace"), resp.status
        except urllib.error.HTTPError as err:
            return err.read().decode("utf-8", errors="replace"), err.code
        except urllib.error.URLError as err:
            print(f"HTTP error for {url}: {err}", file=sys.stderr)
            return "", 0


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------
def node_text(node) -> str:
    """Normalized text content (whitespace, non-breaking spaces)."""
    if node is None:
        return ""
    text = node.get_text()
    text = text.replace("\xa0", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def detect_doc_type(title: str, filename: str) -> str:
    """Derive the document type from title/filename."""
    haystack = (title + " " + filename).lower()
    for needle, label in DOC_TYPE_MAP:
        if needle in haystack:
            return label
    return "other"


def clean_link_title(anchor) -> str:
    """Clean the title attribute (strip the '… im PDF-Format öffnen' suffix)."""
    title = anchor.get("title", "").strip()
    title = re.sub(r"\s+im\s+PDF-Format.*$", "", title).strip()
    if not title:
        title = node_text(anchor) or urllib.parse.unquote(anchor.get("href", "").rsplit("/", 1)[-1])
    return title


def collect_pdf_anchors(context) -> list[dict]:
    """Collect all PDF links below a context node."""
    docs = []
    for a in context.find_all("a", href=True):
        href = a["href"]
        if not href.lower().endswith(".pdf"):
            continue
        link_text = node_text(a)
        size_hint = ""
        if m := re.search(r"\((\d+(?:[.,]\d+)?\s*(?:KB|MB))\)", link_text, re.IGNORECASE):
            size_hint = m.group(1).replace(",", ".")
        filename = urllib.parse.unquote(href.rsplit("/", 1)[-1])
        title = clean_link_title(a)
        docs.append({
            "url": href,
            "filename": filename,
            "title": title,
            "type": detect_doc_type(title, filename),
            "size_hint": size_hint,
        })
    return docs


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    today = dt.datetime.now(TIMEZONE).date()
    parser = argparse.ArgumentParser(description="Scraper for ratsinfo.flensburg.de/termine")
    parser.add_argument("--start", help="start date YYYY-MM-DD (default: first day of the current month)")
    parser.add_argument("--end", help="end date YYYY-MM-DD (default: last day of the current month)")
    parser.add_argument("--out", default="data/documents.json", help="output file (JSON)")
    args = parser.parse_args()
    args.start_date = dt.date.fromisoformat(args.start) if args.start else today.replace(day=1)
    args.end_date = dt.date.fromisoformat(args.end) if args.end else (
        (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    )
    return args


def main() -> None:
    runlog.setup("scrape")   # mirror all output into log/scrape_<timestamp>.log
    args = parse_args()
    client = HttpClient()

    # Step 1: load the calendar page to obtain the session cookie and CSRF token
    print("Loading calendar page …", file=sys.stderr)
    body, code = client.get(CALENDAR_PAGE)
    if code != 200 or not (m := re.search(r"X-CSRF-Token': '([a-f0-9]{64})'", body)):
        print(f"Error: could not load the calendar page (HTTP {code}).", file=sys.stderr)
        sys.exit(1)
    csrf_token = m.group(1)

    # Step 2: fetch the meetings as JSON
    query = urllib.parse.urlencode({
        "start": args.start_date.isoformat() + "T00:00:00",
        "end": args.end_date.isoformat() + "T23:59:59",
    })
    print(f"Fetching meetings from {args.start_date:%d.%m.%Y} to {args.end_date:%d.%m.%Y} …", file=sys.stderr)
    body, code = client.get(EVENTS_URL + "?" + query, headers={
        "X-CSRF-Token": csrf_token,
        "X-Requested-With": "XMLHttpRequest",
        "Referer": CALENDAR_PAGE,
        "Accept": "application/json",
    })
    try:
        events = json.loads(body).get("events")
    except (json.JSONDecodeError, AttributeError):
        events = None
    if not isinstance(events, list):
        print(f"Error: meetings response is not the expected JSON (HTTP {code}).", file=sys.stderr)
        sys.exit(1)
    print(f"{len(events)} meetings found.", file=sys.stderr)

    meetings: list[dict] = []
    all_documents: list[dict] = []
    doc_index: dict[str, int] = {}

    # Step 3: fetch the meeting detail pages and collect the documents
    for idx, event in enumerate(events, start=1):
        title = event.get("title", "")
        start_iso = event.get("start") or ""
        end_iso = event.get("end")
        place = event.get("place")
        detail_url = event.get("url")

        print(f"[{idx}/{len(events)}] {title} ({start_iso[:10]})", file=sys.stderr)

        # Committee and session number from the title, e.g. "Hauptausschuss, 53. Sitzung"
        committee, session_number = title, None
        if m := re.match(r"^(.*),\s*(\d+)\.\s*Sitzung$", title):
            committee, session_number = m.group(1), int(m.group(2))

        meeting = {
            "title": title,
            "committee": committee,
            "session_number": session_number,
            "date": start_iso[:10] or None,
            "time_start": start_iso[11:16] or None,
            "time_end": end_iso[11:16] if end_iso else None,
            "datetime_start": start_iso or None,
            "datetime_end": end_iso or None,
            "location": re.sub(r"\s+", " ", place).strip() if place else None,
            "detail_url": detail_url,
            "documents": [],
            "agenda_items": [],
        }

        if detail_url:
            detail_body, detail_code = client.get(detail_url)
            if detail_code == 200:
                soup = BeautifulSoup(detail_body, "html.parser")

                # --- Header table of the meeting (invitation, minutes, session package …)
                for th in soup.find_all("th"):
                    label = node_text(th).rstrip(":")
                    if label not in HEADER_LABELS:
                        continue
                    td = th.find_next_sibling("td")
                    if td is None:
                        continue
                    if label == "Termin":
                        meeting["termin_text"] = node_text(td)
                    elif label == "Ort" and not meeting["location"]:
                        meeting["location"] = node_text(td)
                    elif label != "Sitzung":
                        for doc in collect_pdf_anchors(td):
                            doc.update(scope="meeting", section=HEADER_LABELS[label],
                                       top=None, agenda_item=None, reference=None)
                            meeting["documents"].append(doc)

                # --- Agenda rows (agenda items with motions/resolution texts)
                for row in soup.find_all("tr", class_=re.compile(r"\btop-")):
                    cells = row.find_all("td")
                    if not cells:
                        continue
                    top_number = item_title = reference = ""
                    for td in cells:
                        classes = " ".join(td.get("class", []))
                        if "topnrtext" in classes:
                            top_number = node_text(td)
                        elif "bezeichnung" in classes:
                            item_title = node_text(td)
                        elif "nummer" in classes:
                            reference = node_text(td)
                    row_docs = collect_pdf_anchors(row)
                    if not top_number and not item_title and not row_docs:
                        continue
                    public = "nichtoeff" not in " ".join(row.get("class", []))
                    for doc in row_docs:
                        doc.update(scope="agenda_item", section="agenda item",
                                   top=top_number or None, agenda_item=item_title or None,
                                   reference=reference or None)
                    meeting["agenda_items"].append({
                        "number": top_number or None,
                        "title": item_title or None,
                        "reference": reference or None,
                        "public": public,
                        "documents": row_docs,
                    })
            else:
                print(f"  Warning: detail page not reachable (HTTP {detail_code}).", file=sys.stderr)

        meetings.append(meeting)

        # --- Maintain the flat, deduplicated document list
        def attach(doc: dict) -> None:
            ctx = {
                "meeting_title": meeting["title"],
                "committee": meeting["committee"],
                "session_number": meeting["session_number"],
                "meeting_date": meeting["date"],
                "meeting_time": meeting["time_start"],
                "location": meeting["location"],
                "detail_url": meeting["detail_url"],
                "scope": doc.get("scope"),
                "section": doc.get("section"),
                "top": doc.get("top"),
                "agenda_item": doc.get("agenda_item"),
                "reference": doc.get("reference"),
            }
            url = doc["url"]
            if url in doc_index:
                all_documents[doc_index[url]]["found_in"].append(ctx)
            else:
                doc_index[url] = len(all_documents)
                all_documents.append({
                    "url": url,
                    "filename": doc["filename"],
                    "title": doc["title"],
                    "type": doc["type"],
                    "size_hint": doc["size_hint"],
                    "found_in": [ctx],
                })

        for doc in meeting["documents"]:
            attach(doc)
        for item in meeting["agenda_items"]:
            for doc in item["documents"]:
                attach(doc)

    # Step 4: write the JSON output
    result = {
        "source": CALENDAR_PAGE,
        "scraped_at": dt.datetime.now(TIMEZONE).isoformat(timespec="seconds"),
        "period": {
            "start": args.start_date.isoformat(),
            "end": args.end_date.isoformat(),
        },
        "meeting_count": len(meetings),
        "document_count": len(all_documents),
        "meetings": meetings,
        "documents": all_documents,
    }

    try:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
    except OSError as err:
        print(f"Error: could not write output file '{args.out}': {err}", file=sys.stderr)
        sys.exit(1)

    print(f"\nDone: {len(meetings)} meetings, {len(all_documents)} unique PDF documents.", file=sys.stderr)
    print(f"Output: {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
