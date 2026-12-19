#!/usr/bin/env python3
"""
Recherche scraper for https://ratsinfo.flensburg.de/recherche

Scrapes all PDF documents that the site's full-text search ("Recherche")
returns for a search query, e.g.:

  python3 scrape_recherche.py --terms twedtinger
  python3 scrape_recherche.py --query "https://ratsinfo.flensburg.de/recherche?terms=twedtinger"

The search is a two-step flow (like the calendar page in scrape.py):
  1. GET  /recherche?terms=...   -> "Bitte warten" page with a one-time
     reqid + csrftoken in a hidden form.
  2. POST the hidden form         -> 302 to the result page
     (/recherche/?__=<token>). The result tables are paginated per table;
     all result pages are collected by following the "Seite N von M"
     paging links (BFS, deduplicated by URL).

Results are MERGED into data/documents.json (the export of scrape.py):
  - a hit whose URL is already in the export gets an additional
    found_in context (scope "recherche"); documents and contexts are
    never removed or overwritten.
  - unknown URLs are appended as new documents.
The ingest is purely additive (it never deletes points), so `make
ingest` afterwards simply indexes the new documents on top of what is
already in the collection. Note that `make scrape` rewrites the export
with the calendar data only - recherche documents then vanish from
documents.json but stay indexed in Qdrant.

Usage:
  python3 scrape_recherche.py --terms <search terms> [--out data/documents.json] [--dry-run]

Dependencies: BeautifulSoup (pip install beautifulsoup4).
HTTP uses only the Python standard library.
"""

from __future__ import annotations

import argparse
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
USER_AGENT = "FlensburgRatsinfoScraper/1.0 (+local analysis)"

# Page size requested from the server (the site caps this at 25)
PAGE_SIZE = 50
# Retries when the search is still running and the POST returns the wait page
MAX_WAIT_RETRIES = 3

# Result tables on the result page carry a class "table-recherche.<typ>"
RESULT_TABLE_CLASS = re.compile(r"\btable-recherche\.")
# Paging links: aria-label="Seite 2 von 3 anzeigen"
PAGE_LINK_LABEL = re.compile(r"^Seite\s+(\d+)\s+von\s+(\d+)")
# Meeting link: "Sitzung am Donnerstag, 17.10.2024 16:02 Uhr des Gremiums Ratsversammlung anzeigen"
MEETING_LABEL = re.compile(
    r"Sitzung am \w+,\s*(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}:\d{2})\s+Uhr"
    r"(?:\s+des Gremiums\s+(.+?)\s+anzeigen)?"
)
# Reference/motion number, e.g. "RV-102/2024"
REFERENCE_RE = re.compile(r"\b([A-Z]{1,5}-\d+/\d{4})\b")
# Trailing parenthesized remarks on the document title: date and size hints
TITLE_SUFFIX_RE = re.compile(
    r"\s*\((?:aktualisiert|exportiert|erstellt|geändert|Stand):?\s*\d{2}\.\d{2}\.\d{4}\)\s*$"
)
SIZE_HINT_RE = re.compile(r"\((\d+(?:[.,]\d+)?\s*(?:KB|MB))\)", re.IGNORECASE)

# Map (substring in title/filename) -> document type label.
# Same list as scrape.py plus "anlage" (recherche hits include the
# "Anlagen" table, whose documents have no calendar equivalent).
DOC_TYPE_MAP = [
    ("anlage", "attachment"),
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

    def request(self, url: str, data: bytes | None = None,
                headers: dict[str, str] | None = None) -> tuple[str, int, str]:
        """Send a GET (data=None) or POST request, return (body, status, final URL)."""
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            **(headers or {}),
        })
        if data is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with self.opener.open(req, timeout=60) as resp:
                return (resp.read().decode("utf-8", errors="replace"),
                        resp.status, resp.geturl())
        except urllib.error.HTTPError as err:
            return (err.read().decode("utf-8", errors="replace"), err.code, err.geturl())
        except urllib.error.URLError as err:
            print(f"HTTP error for {url}: {err}", file=sys.stderr)
            return "", 0, url

    def get(self, url: str, referer: str | None = None) -> tuple[str, int, str]:
        headers = {"Referer": referer} if referer else {}
        return self.request(url, headers=headers)

    def post(self, url: str, fields: dict[str, str],
             referer: str | None = None) -> tuple[str, int, str]:
        data = urllib.parse.urlencode(fields).encode()
        headers = {"Referer": referer} if referer else {}
        return self.request(url, data=data, headers=headers)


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


def clean_title(title: str) -> str:
    """Strip the '… im PDF-Format öffnen' suffix and trailing
    parenthesized remarks (update date, size hint) from a document title."""
    title = re.sub(r"\s+im\s+PDF-Format.*$", "", title).strip()
    while True:
        stripped = TITLE_SUFFIX_RE.sub("", title)
        size_stripped = re.sub(r"\s*\(\d+(?:[.,]\d+)?\s*(?:KB|MB)\)\s*$", "",
                               stripped, flags=re.IGNORECASE).strip()
        if size_stripped == title:
            return title
        title = size_stripped


def extract_hits(soup: BeautifulSoup) -> list[dict]:
    """Collect the PDF hits of all result tables on one result page."""
    hits: list[dict] = []
    for table in soup.find_all("table", class_=RESULT_TABLE_CLASS):
        caption = table.find("caption")
        result_kind = node_text(caption) if caption else "Dokumente"
        for row in table.find_all("tr"):
            pdf_anchor = None
            for a in row.find_all("a", class_="link-element", href=True):
                href = a["href"]
                if "/sdnetrim/" in href and ".pdf" in href:
                    pdf_anchor = a
                    break
            if pdf_anchor is None:
                continue

            url = pdf_anchor["href"].split("#", 1)[0]
            filename = urllib.parse.unquote(url.rsplit("/", 1)[-1])
            raw_title = (pdf_anchor.get("title", "").strip()
                         or pdf_anchor.get("aria-label", "").strip())
            size_hint = ""
            if m := SIZE_HINT_RE.search(raw_title):
                size_hint = m.group(1).replace(",", ".")
            title = clean_title(raw_title)

            # Context cell: document/vorgang span, meeting link, subject, excerpt
            ctx_span = meeting_link = None
            subject = ""
            excerpt_cell = row.find("td", class_=re.compile(r"\bcolumn-volltextAuszug\b"))
            if excerpt_cell is not None:
                # first classless span: "<document/vorgang> - <committee>"
                ctx_span = excerpt_cell.find("span", class_=False)
                for a in excerpt_cell.find_all("a", href=True):
                    label = a.get("aria-label", "")
                    if "Sitzung am" in label:
                        meeting_link = a
                        break
                if m := excerpt_cell.find(class_="search_result_subject"):
                    subject = node_text(m)

            context_text = node_text(ctx_span)
            meeting_date = meeting_time = detail_url = None
            committee = ""
            if meeting_link is not None:
                detail_url = meeting_link["href"].split("#", 1)[0]
                if m := MEETING_LABEL.search(meeting_link.get("aria-label", "")):
                    day, month, year, meeting_time, gremium = m.groups()
                    meeting_date = f"{year}-{month}-{day}"
                    committee = (gremium or "").strip()
            if not committee:
                # context span format: "<document> - <committee>"
                if " - " in context_text:
                    committee = context_text.rsplit(" - ", 1)[1].strip()
                else:
                    committee = subject

            meeting_title = context_text or title
            session_number = None
            if m := re.search(r"(\d+)\.\s*Sitzung", context_text):
                session_number = int(m.group(1))
            reference = None
            for source_text in (context_text, title):
                if m := REFERENCE_RE.search(source_text):
                    reference = m.group(1)
                    break

            hits.append({
                "url": url,
                "filename": filename,
                "title": title,
                "type": detect_doc_type(title, filename),
                "size_hint": size_hint,
                "result_kind": result_kind,
                "context": {
                    "meeting_title": meeting_title,
                    "committee": committee,
                    "session_number": session_number,
                    "meeting_date": meeting_date,
                    "meeting_time": meeting_time,
                    "location": None,
                    "detail_url": detail_url,
                    "scope": "recherche",
                    "section": "recherche",
                    "top": None,
                    "agenda_item": None,
                    "reference": reference,
                },
            })
    return hits


def parse_form_tokens(body: str) -> tuple[str, str] | None:
    """Extract (reqid, csrftoken) from the hidden recherche form."""
    reqid = re.search(r'name="reqid"\s+value="([^"]+)"', body)
    csrf = re.search(r'name="csrftoken"\s+value="([^"]+)"', body)
    if reqid and csrf:
        return reqid.group(1), csrf.group(1)
    return None


# ---------------------------------------------------------------------------
# Search flow
# ---------------------------------------------------------------------------
def run_search(client: HttpClient, query_url: str) -> tuple[str, str]:
    """Execute the recherche flow for a query URL.
    Returns (result page HTML, result page URL)."""
    body, code, url = client.get(query_url)
    if code != 200:
        raise RuntimeError(f"could not load the recherche page (HTTP {code})")

    # Fast path: the server answered with results directly (no wait page form)
    if parse_form_tokens(body) is None:
        return body, url

    for attempt in range(1, MAX_WAIT_RETRIES + 1):
        tokens = parse_form_tokens(body)
        if tokens is None:
            raise RuntimeError("could not find the search form (reqid/csrftoken)")
        reqid, csrf = tokens
        fields = {
            "reqid": reqid,
            "terms": terms_from_url(query_url),
            "keywords": "",
            "typ": "-1",
            "idgremium": "-1",
            "datefrom": "",
            "dateto": "",
            "count": str(PAGE_SIZE),
            "csrftoken": csrf,
        }
        body, code, result_url = client.post(query_url, fields, referer=url)
        if code != 200:
            raise RuntimeError(f"the search POST failed (HTTP {code})")
        if "Die Suche wird ausgeführt" in body:
            # Still running: the wait page carries a fresh reqid, POST again
            print(f"  search still running, retrying ({attempt}/{MAX_WAIT_RETRIES}) …",
                  file=sys.stderr)
            continue
        if "nicht mehr gültig" in body:
            # The reqid expired; reload the form and try again
            print(f"  search form expired, retrying ({attempt}/{MAX_WAIT_RETRIES}) …",
                  file=sys.stderr)
            body, code, url = client.get(query_url)
            continue
        return body, result_url
    raise RuntimeError("the search did not complete; try again later")


def crawl_results(client: HttpClient, first_body: str, first_url: str) -> list[dict]:
    """Crawl all result pages; return the deduplicated hits.

    The paging links carry one-time tokens: the same logical page can be
    reachable under several URLs (each rendered page regenerates the
    tokens of the other tables' paging). Pages are therefore deduplicated
    by their content (the set of PDF URLs), and paging links are only
    followed from pages whose content has not been seen yet."""
    hits_by_url: dict[str, dict] = {}
    seen_content: set[frozenset[str]] = set()
    visited_urls: set[str] = set()
    queue: list[tuple[str | None, str]] = [(first_body, first_url)]
    pages = 0

    def process(body: str, url: str) -> None:
        nonlocal pages
        visited_urls.add(url)
        pages += 1
        soup = BeautifulSoup(body, "html.parser")
        page_hits = extract_hits(soup)
        content = frozenset(hit["url"] for hit in page_hits)
        is_new = content not in seen_content and bool(content)
        seen_content.add(content)
        for hit in page_hits:
            known = hits_by_url.get(hit["url"])
            if known is None:
                hits_by_url[hit["url"]] = hit
            elif (known["context"]["detail_url"] is None
                    and hit["context"]["detail_url"] is not None):
                # same PDF in two tables (e.g. Dokumente + Anlagen):
                # keep the richer context (the one with a meeting link)
                known["context"] = hit["context"]
        if is_new:
            for a in soup.find_all("a", attrs={"aria-label": True}):
                if PAGE_LINK_LABEL.match(a["aria-label"].strip()):
                    href = a.get("href", "").split("#", 1)[0]
                    if href.startswith("http") and href not in visited_urls:
                        queue.append((None, href))

    process(first_body, first_url)
    while queue:
        body, url = queue.pop(0)
        if url in visited_urls:
            continue
        body, code, fetched_url = client.get(url, referer=first_url)
        if code != 200:
            print(f"  Warning: result page not reachable (HTTP {code}).",
                  file=sys.stderr)
            continue
        process(body, fetched_url)

    print(f"  {pages} result page(s) fetched.", file=sys.stderr)
    return list(hits_by_url.values())


# ---------------------------------------------------------------------------
# Merge into the documents export
# ---------------------------------------------------------------------------
def merge_hits(export: dict, hits: list[dict]) -> tuple[int, int]:
    """Merge the hits into the export's documents list (in place).
    Returns (number of new documents, number of added contexts)."""
    docs_by_url = {doc["url"]: doc for doc in export.get("documents", [])}
    new_docs = new_contexts = 0
    for hit in hits:
        ctx = hit["context"]
        doc = docs_by_url.get(hit["url"])
        if doc is None:
            export["documents"].append({
                "url": hit["url"],
                "filename": hit["filename"],
                "title": hit["title"],
                "type": hit["type"],
                "size_hint": hit["size_hint"],
                "found_in": [ctx],
            })
            docs_by_url[hit["url"]] = export["documents"][-1]
            new_docs += 1
        elif ctx not in doc["found_in"]:
            doc["found_in"].append(ctx)
            new_contexts += 1
    export["document_count"] = len(export["documents"])
    return new_docs, new_contexts


def terms_from_url(url: str) -> str:
    """Extract the search terms from a recherche query URL."""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    return (params.get("terms") or [""])[0]


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape the documents of a ratsinfo.flensburg.de recherche query "
                    "and merge them into data/documents.json")
    parser.add_argument("--terms", help="search terms, e.g. 'twedtinger'")
    parser.add_argument("--query",
                        help="full query URL, e.g. 'https://ratsinfo.flensburg.de/recherche?terms=twedtinger'")
    parser.add_argument("--out", default="data/documents.json",
                        help="export file to merge into (JSON)")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and parse only; report what would be merged, write nothing")
    args = parser.parse_args()

    if not args.terms and not args.query:
        parser.error("either --terms or --query is required")
    if args.query:
        args.terms = terms_from_url(args.query) or args.terms
        args.query_url = args.query
    else:
        args.query_url = BASE_URL + "/recherche?terms=" + urllib.parse.quote(args.terms)
    if not args.terms:
        parser.error("no search terms found in the query URL")
    return args


def main() -> None:
    runlog.setup("recherche")   # mirror all output into log/recherche_<timestamp>.log
    args = parse_args()
    client = HttpClient()

    # Load the export (merge model: the calendar scrape is the base)
    if not args.dry_run and not os.path.exists(args.out):
        print(f"Error: {args.out} does not exist. The recherche scraper merges into "
              f"the calendar export — run 'make scrape' first (or pass --dry-run "
              f"to inspect the hits without an export).", file=sys.stderr)
        sys.exit(1)
    export: dict = {}
    if os.path.exists(args.out):
        try:
            with open(args.out, encoding="utf-8") as fh:
                export = json.load(fh)
        except (OSError, json.JSONDecodeError) as err:
            print(f"Error: could not read {args.out}: {err}", file=sys.stderr)
            sys.exit(1)
    export.setdefault("documents", [])

    print(f"Running recherche for '{args.terms}' …", file=sys.stderr)
    body, result_url = run_search(client, args.query_url)
    hits = crawl_results(client, body, result_url)
    print(f"{len(hits)} unique PDF document(s) found.", file=sys.stderr)

    for hit in hits:
        ctx = hit["context"]
        when = ctx["meeting_date"] or "unknown date"
        print(f"  [{hit['type']}] {hit['title']} ({when})", file=sys.stderr)

    new_docs, new_contexts = merge_hits(export, hits)
    print(f"\nMerge into {args.out}: {new_docs} new document(s), "
          f"{new_contexts} added context(s), "
          f"{len(export['documents'])} document(s) total.", file=sys.stderr)

    if args.dry_run:
        print("Dry run: nothing written.", file=sys.stderr)
        return

    try:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        os.makedirs(out_dir, exist_ok=True)
        tmp_path = f"{args.out}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(export, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, args.out)
    except OSError as err:
        print(f"Error: could not write output file '{args.out}': {err}", file=sys.stderr)
        sys.exit(1)

    print(f"\nDone. Index the new documents with: make ingest", file=sys.stderr)


if __name__ == "__main__":
    main()
