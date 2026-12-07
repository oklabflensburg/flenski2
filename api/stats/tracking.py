#!/usr/bin/env python3
"""
Persistent request log for the statistics dashboard (GET /stats).

Every search request handled by this API (recorded by the middleware in
app.py) and every request reported by another service via POST /stats/track
(chat turns from the Flenski chat service, ingest runs from the ingest
pipeline) is appended to a small SQLite database in DATA_DIR, so the
counters survive container restarts. Chat questions themselves are never
stored - only that a chat turn happened, how long it took and how many
Mistral tokens it used (prompt/completion). For searches, the embedding
token count of the query is recorded; for ingest runs, the embedding
tokens of all processed chunks.

Entries older than RETENTION_DAYS are pruned automatically.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections import Counter
from contextlib import closing
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")
RETENTION_DAYS = 90
RECENT_DAYS = 14
RECENT_LIMIT = 25

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    client TEXT,
    status INTEGER,
    duration_ms INTEGER,
    query TEXT,
    mode TEXT,
    results INTEGER,
    tokens_prompt INTEGER,
    tokens_completion INTEGER
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests (ts);
"""

_EMPTY_BLOCK = {"total": 0, "last_24h": 0, "avg_ms": None, "errors": 0,
                "tokens_prompt": 0, "tokens_completion": 0, "tokens_total": 0}
_EMPTY_TOTAL = {"tokens_prompt": 0, "tokens_completion": 0, "tokens_total": 0}
EMPTY_STATS: dict = {
    "search": dict(_EMPTY_BLOCK),
    "chat": dict(_EMPTY_BLOCK),
    "ingest": dict(_EMPTY_BLOCK),
    "total": dict(_EMPTY_TOTAL),
    "per_day": [],
    "recent": [],
}


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.executescript(_SCHEMA)
    # Databases created before token tracking: add the missing columns
    columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    for name in ("tokens_prompt", "tokens_completion"):
        if name not in columns:
            conn.execute(f"ALTER TABLE requests ADD COLUMN {name} INTEGER")
    return conn


def record(db_path: str, *, kind: str, client: str | None = None,
           status: int | None = None, duration_ms: int | None = None,
           query: str | None = None, mode: str | None = None,
           results: int | None = None, tokens_prompt: int | None = None,
           tokens_completion: int | None = None) -> None:
    """Append one request to the log."""
    with closing(connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO requests (ts, kind, client, status, duration_ms, query, mode, results, "
            "tokens_prompt, tokens_completion) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now_utc(), kind, client, status, duration_ms, query, mode, results,
             tokens_prompt, tokens_completion),
        )
        conn.commit()


def _kind_block(totals: dict, recent_counts: dict, kind: str) -> dict:
    total = totals.get(kind, {})
    tokens_prompt = total.get("tokens_prompt") or 0
    tokens_completion = total.get("tokens_completion") or 0
    return {
        "total": total.get("total", 0),
        "last_24h": recent_counts.get(kind, 0),
        "avg_ms": total.get("avg_ms"),
        "errors": total.get("errors", 0),
        "tokens_prompt": tokens_prompt,
        "tokens_completion": tokens_completion,
        "tokens_total": tokens_prompt + tokens_completion,
    }


def request_stats(db_path: str) -> dict:
    """Aggregate the request log: totals, per-day counts of the last
    RECENT_DAYS (grouped by Europe/Berlin date) and the most recent
    requests. Prunes entries older than RETENTION_DAYS."""
    now = dt.datetime.now(dt.timezone.utc)
    prune_cutoff = (now - dt.timedelta(days=RETENTION_DAYS)).isoformat(timespec="seconds")
    day_cutoff = (now - dt.timedelta(days=RECENT_DAYS - 1)).isoformat(timespec="seconds")
    hour_cutoff = (now - dt.timedelta(hours=24)).isoformat(timespec="seconds")

    with closing(connect(db_path)) as conn:
        conn.execute("DELETE FROM requests WHERE ts < ?", (prune_cutoff,))
        conn.commit()

        totals: dict[str, dict] = {}
        for kind, count, avg_ms, errors, tokens_prompt, tokens_completion in conn.execute(
                "SELECT kind, COUNT(*), AVG(duration_ms), "
                "SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END), "
                "SUM(tokens_prompt), SUM(tokens_completion) "
                "FROM requests GROUP BY kind"):
            totals[kind] = {
                "total": count,
                "avg_ms": round(avg_ms) if avg_ms is not None else None,
                "errors": errors or 0,
                "tokens_prompt": tokens_prompt or 0,
                "tokens_completion": tokens_completion or 0,
            }

        recent_counts = {kind: count for kind, count in conn.execute(
            "SELECT kind, COUNT(*) FROM requests WHERE ts >= ? GROUP BY kind",
            (hour_cutoff,))}

        per_day_rows = list(conn.execute(
            "SELECT ts, kind FROM requests WHERE ts >= ?", (day_cutoff,)))

        recent = [
            {"ts": ts, "kind": kind, "client": client, "status": status,
             "duration_ms": duration_ms, "query": query, "mode": mode,
             "results": results, "tokens_prompt": tokens_prompt,
             "tokens_completion": tokens_completion}
            for ts, kind, client, status, duration_ms, query, mode, results,
                tokens_prompt, tokens_completion
            in conn.execute(
                "SELECT ts, kind, client, status, duration_ms, query, mode, results, "
                "tokens_prompt, tokens_completion "
                "FROM requests ORDER BY id DESC LIMIT ?", (RECENT_LIMIT,))
        ]

    # Day buckets in local time (Europe/Berlin), not UTC
    counters: dict[str, Counter] = {}
    for ts, kind in per_day_rows:
        day = dt.datetime.fromisoformat(ts).astimezone(BERLIN).date().isoformat()
        counters.setdefault(day, Counter())[kind] += 1
    today = now.astimezone(BERLIN).date()
    per_day = []
    for offset in range(RECENT_DAYS - 1, -1, -1):
        day = (today - dt.timedelta(days=offset)).isoformat()
        counted = counters.get(day, {})
        per_day.append({"day": day, "search": counted.get("search", 0),
                        "chat": counted.get("chat", 0)})

    # Token totals across all kinds (chat, search, ingest)
    all_tokens_prompt = sum(block["tokens_prompt"] for block in totals.values())
    all_tokens_completion = sum(block["tokens_completion"] for block in totals.values())

    return {
        "search": _kind_block(totals, recent_counts, "search"),
        "chat": _kind_block(totals, recent_counts, "chat"),
        "ingest": _kind_block(totals, recent_counts, "ingest"),
        "total": {
            "tokens_prompt": all_tokens_prompt,
            "tokens_completion": all_tokens_completion,
            "tokens_total": all_tokens_prompt + all_tokens_completion,
        },
        "per_day": per_day,
        "recent": recent,
    }


def list_requests(db_path: str, *, page: int = 1, per_page: int = 25) -> dict:
    """One page of the full request log, newest first, for the dashboard's
    paginated request table. Unlike request_stats() this returns every
    stored request (within the retention window), not just a summary."""
    page = max(page, 1)
    per_page = max(1, min(per_page, 200))
    with closing(connect(db_path)) as conn:
        total = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        rows = list(conn.execute(
            "SELECT ts, kind, client, status, duration_ms, query, mode, results, "
            "tokens_prompt, tokens_completion "
            "FROM requests ORDER BY id DESC LIMIT ? OFFSET ?",
            (per_page, (page - 1) * per_page)))
    requests = [
        {"ts": ts, "kind": kind, "client": client, "status": status,
         "duration_ms": duration_ms, "query": query, "mode": mode,
         "results": results, "tokens_prompt": tokens_prompt,
         "tokens_completion": tokens_completion}
        for ts, kind, client, status, duration_ms, query, mode, results,
            tokens_prompt, tokens_completion in rows
    ]
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": max((total + per_page - 1) // per_page, 1),
        "requests": requests,
    }
