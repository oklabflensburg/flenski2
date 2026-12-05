#!/usr/bin/env python3
"""
Delete a Qdrant collection.

Removes the collection and all its stored vectors, and resets the local
ingest state (data/ingest_state.json) when the deleted collection is the
one tracked by the state. Use --collection to
select a name other than the default (env QDRANT_COLLECTION). The script
refuses to run without --yes unless stdin is a terminal and the user
confirms interactively.

Usage (container):
  docker compose run --rm scraper scripts/delete_collection.py --yes

  make delete-collection                 # default collection, asks for confirmation
  make delete-collection ARGS="--collection foo --yes"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

STATE_PATH = "data/ingest_state.json"


def qdrant_request(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    """Send a request to the Qdrant REST API, return (status code, JSON body)."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read())
        except json.JSONDecodeError:
            return err.code, {}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Delete a Qdrant collection and all its stored vectors")
    parser.add_argument("--collection",
                        default=os.environ.get("QDRANT_COLLECTION", "documents"),
                        help="collection name (env QDRANT_COLLECTION, default 'documents')")
    parser.add_argument("--yes", action="store_true",
                         help="do not ask for confirmation (for scripts)")
    args = parser.parse_args()

    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    base = f"{qdrant_url}/collections/{args.collection}"

    status, body = qdrant_request("GET", base)
    if status == 404:
        print(f"Collection '{args.collection}' does not exist. Nothing to delete.")
        return
    if status != 200:
        print(f"Error: could not reach Qdrant: HTTP {status} {body}", file=sys.stderr)
        sys.exit(1)
    points = body.get("result", {}).get("points_count", "?")

    if not args.yes:
        if not sys.stdin.isatty():
            print("Error: confirmation needs a terminal; pass --yes to skip it",
                  file=sys.stderr)
            sys.exit(1)
        answer = input(
            f"Delete collection '{args.collection}' ({points} points)? "
            "ALL stored vectors will be lost!\n"
            "Type 'yes' to confirm: ").strip().lower()
        if answer != "yes":
            print("Cancelled.")
            return

    status, body = qdrant_request("DELETE", base)
    if status not in (200, 201):
        print(f"Error: could not delete collection: HTTP {status} {body}", file=sys.stderr)
        sys.exit(1)

    print(f"Deleted collection '{args.collection}' ({points} points).")

    # Reset the ingest state: the tracked vectors are gone, so the next
    # ingest must reprocess everything. The state belongs to the collection
    # named by QDRANT_COLLECTION; leave it alone for other collections.
    state_collection = os.environ.get("QDRANT_COLLECTION", "documents")
    if args.collection == state_collection and os.path.exists(STATE_PATH):
        os.remove(STATE_PATH)
        print(f"Removed ingest state ({STATE_PATH}).")


if __name__ == "__main__":
    main()
