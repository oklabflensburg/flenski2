#!/usr/bin/env python3
"""
Interactive management tool for the Ratsinfo Flensburg stack.

An interactive alternative to the make targets: same actions, but with
prompts for the parameters instead of ARGS="..." on the command line.

Usage:
  python3 manage.py        # interactive menu
  make menu                 # same, via the Makefile

Only uses the Python standard library (runs on the host, where docker
and make are available).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

# Accepts plain ports ("8000") and bind specs ("127.0.0.1:18000")
_raw_port = os.environ.get("API_PORT", "8000")
API_PORT = _raw_port.rsplit(":", 1)[-1]
API_URL = f"http://localhost:{API_PORT}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def run(command: list[str]) -> None:
    """Run a command, let Ctrl+C interrupt it without killing the menu."""
    try:
        subprocess.run(command, check=False)
    except KeyboardInterrupt:
        print("\n(interrupted)")


def make(target: str, *args: str) -> None:
    """Run a make target with optional extra arguments."""
    run(["make", target, *args])


def ask(prompt: str, default: str = "") -> str:
    """Prompt for input; show and return the default when nothing is typed."""
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def ask_date(prompt: str, default: str) -> str:
    """Prompt for a date (YYYY-MM-DD); validate the format."""
    while True:
        value = ask(prompt, default)
        try:
            dt.date.fromisoformat(value)
            return value
        except ValueError:
            print(f"  Invalid date: {value!r} (expected YYYY-MM-DD)")


def confirm(prompt: str) -> bool:
    """Ask for an explicit confirmation."""
    return input(f"{prompt} Type 'yes' to confirm: ").strip().lower() == "yes"


def pause() -> None:
    """Keep an action's output on screen until the user has read it."""
    try:
        input("\n(Press Enter to return to the menu) ")
    except EOFError:
        raise SystemExit from None


# ---------------------------------------------------------------------------
# Menu actions
# ---------------------------------------------------------------------------
def action_scrape() -> None:
    today = dt.date.today()
    first = today.replace(day=1).isoformat()
    last = (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    print("\nScrape council meetings into data/documents.json")
    start = ask_date("  Start date", first)
    end = ask_date("  End date", last.isoformat())
    out = ask("  Output file", "data/documents.json")
    args = f"--start {start} --end {end} --out /app/{os.path.basename(out)}"
    make("scrape", f"ARGS={args}")
    if out != f"data/{os.path.basename(out)}":
        print(f"  Note: the container writes to /app/{os.path.basename(out)}")


def action_ingest() -> None:
    print("\nIngest data/documents.json into the Qdrant collection")
    print("  Always processes ALL documents that are not ingested yet.")
    print("  1) full ingest (only new documents)")
    print("  2) dry run (download, extract, chunk - no vectors, no upserts)")
    print("  3) rebuild (reprocess ALL documents, refreshes vectors)")
    choice = ask("  Mode", "1")
    args = {"1": "", "2": "--dry-run", "3": "--rebuild"}.get(choice)
    if args is None:
        print("  Invalid choice.")
        return
    make("ingest", f"ARGS={args}".strip())


def action_logs() -> None:
    print("\nFollow logs (Ctrl+C to return to the menu)")
    print("  1) qdrant  2) api  3) web  4) all")
    choice = ask("  Service", "4")
    target = {"1": "logs-qdrant", "2": "logs-api", "3": None, "4": "logs"}.get(choice)
    if choice == "3":
        run(["docker", "compose", "logs", "-f", "web"])
    elif target:
        make(target)
    else:
        print("  Invalid choice.")


def action_search() -> None:
    print("\nSearch the ingested documents (via the API)")
    query = ask("  Query")
    if not query:
        return
    mode = ask("  Mode (hybrid/lexical/semantic)", "hybrid")
    if mode not in ("hybrid", "lexical", "semantic"):
        mode = "hybrid"
    try:
        limit = int(ask("  Number of hits", "5"))
    except ValueError:
        limit = 5
    boost = ask("  Recency boost (0.0-1.0)", "0")
    try:
        boost_value = max(0.0, min(1.0, float(boost.replace(",", "."))))
    except ValueError:
        boost_value = 0.0

    body = json.dumps({"query": query, "limit": limit, "mode": mode,
                       "recency_boost": boost_value}).encode()
    req = urllib.request.Request(f"{API_URL}/search", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, json.JSONDecodeError) as err:
        print(f"  API error: {err}")
        return
    if data.get("count", 0) == 0:
        print("  No hits.")
        return
    for hit in data["results"]:
        ctx = (hit.get("found_in") or [{}])[0]
        print(f"\n  [{hit.get('score'):.3f}] {hit.get('title')}")
        print(f"  {hit.get('type')} | {ctx.get('committee')} | {ctx.get('meeting_date')}")
        snippet = (hit.get("text") or "").replace("\n", " ")
        print(f"  {snippet[:200]}…")


def action_delete_collection() -> None:
    print("\nDelete the Qdrant collection (destructive!)")
    name = ask("  Collection name", os.environ.get("QDRANT_COLLECTION", "documents"))
    if not name:
        return
    if confirm(f"  Delete collection '{name}' and ALL its vectors?"):
        make("delete-collection", f"ARGS=--collection {name} --yes")
    else:
        print("  Cancelled.")


def action_purge() -> None:
    print("\nWARNING: this removes the containers AND the Qdrant volume.")
    print("         ALL ingested vectors will be lost.")
    if confirm("  Drop everything?"):
        make("purge")
    else:
        print("  Cancelled.")


def action_reset_pipeline() -> None:
    print("\nWARNING: this removes ALL files the pipeline has produced locally:")
    print("         data/documents.json, data/pdf_cache/, data/.cache/,")
    print("         data/ingest_state.json")
    print("         The Qdrant collection is NOT touched (use the menu")
    print("         option 'Create Qdrant collection' for a fresh collection).")
    if confirm("  Remove all pipeline files?"):
        make("reset-pipeline")
    else:
        print("  Cancelled.")


# ---------------------------------------------------------------------------
# Menu
# ---------------------------------------------------------------------------
MENU = """
===============================
 Ratsinfo Flensburg - Management
===============================
 1) Start stack (Qdrant, API, Web)
 2) Stop stack (data is kept)
 3) Restart stack
 4) Show status
 5) Follow logs
 6) Scrape documents (period prompt)
 7) Create Qdrant collection (from schema)
 8) Delete Qdrant collection   (destructive!)
 9) Ingest documents (all remaining, no time period)
10) Show ingest summary (documents downloaded and in Qdrant)
11) Search documents (via API)
12) Show statistics (from the API)
13) Rebuild images
14) Remove containers, keep data
15) Remove containers AND data   (destructive!)
16) Remove all pipeline files   (destructive! documents.json, caches, state)
 0) Exit
"""

ACTIONS = {
    "1": lambda: make("up"),
    "2": lambda: make("down"),
    "3": lambda: make("restart"),
    "4": lambda: make("status"),
    "5": action_logs,
    "6": action_scrape,
    "7": lambda: make("collection"),
    "8": action_delete_collection,
    "9": action_ingest,
    "10": lambda: make("summary"),
    "11": action_search,
    "12": lambda: make("stats"),
    "13": lambda: make("build"),
    "14": lambda: make("clean"),
    "15": action_purge,
    "16": action_reset_pipeline,
}


def main() -> None:
    while True:
        print(MENU)
        choice = input("Choice: ").strip()
        if choice == "0":
            print("Bye.")
            return
        action = ACTIONS.get(choice)
        if action is None:
            print("Unknown choice.")
            continue
        try:
            action()
        except KeyboardInterrupt:
            print("\n(cancelled)")
        pause()


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nBye.")
