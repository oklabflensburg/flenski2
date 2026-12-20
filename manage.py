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
import os
import subprocess
import sys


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
    make("scrape", f"ARGS=--start {start} --end {end} --out {out}")


def action_recherche() -> None:
    print("\nScrape the documents of a recherche query (site full-text search)")
    print("  and merge them into data/documents.json (nothing is removed).")
    terms = ask("  Search terms (e.g. twedtinger)")
    if not terms:
        print("  Cancelled.")
        return
    make("recherche", f"ARGS=--terms {terms}")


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


def action_rss() -> None:
    print("\nGenerate RSS digests into data/rss/feed_<period>.xml")
    print("  1) daily  2) weekly  3) monthly  4) all")
    choice = ask("  Period", "4")
    period = {"1": "daily", "2": "weekly", "3": "monthly"}.get(choice)
    if choice == "4":
        make("rss")
    elif period:
        make("rss", f"ARGS=--period {period}")
    else:
        print("  Invalid choice.")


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


def action_reset() -> None:
    print("\nWARNING: this deletes the Qdrant collection AND removes all")
    print("         pipeline files: data/documents.json, data/pdf_cache/,")
    print("         data/.cache/, data/ingest_state.json, data/index_stats.json")
    if confirm("  Delete the collection and clear all pipeline files?"):
        make("reset")
    else:
        print("  Cancelled.")


def action_purge() -> None:
    print("\nWARNING: this removes the containers AND the Qdrant volume.")
    print("         ALL ingested vectors will be lost.")
    if confirm("  Drop everything?"):
        make("purge")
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
 7) Scrape recherche query (merge into documents.json)
 8) Create Qdrant collection (from schema)
 9) Reset: delete collection and all pipeline files   (destructive!)
10) Ingest documents (all remaining, no time period)
11) Rebuild images
12) Remove containers, keep data
13) Remove containers AND data   (destructive!)
14) Generate RSS digests (period prompt)
 0) Exit
"""

ACTIONS = {
    "1": lambda: make("up"),
    "2": lambda: make("down"),
    "3": lambda: make("restart"),
    "4": lambda: make("status"),
    "5": action_logs,
    "6": action_scrape,
    "7": action_recherche,
    "8": lambda: make("collection"),
    "9": action_reset,
    "10": action_ingest,
    "11": lambda: make("build"),
    "12": lambda: make("clean"),
    "13": action_purge,
    "14": action_rss,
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
