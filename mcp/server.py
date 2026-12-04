#!/usr/bin/env python3
"""
MCP server exposing the Ratsinfo search/query API.

Tools:
  search - hybrid/lexical/semantic search over the council meeting documents,
           with filters and recency boost (delegates to POST /search)
  health - status of the API and the Qdrant instance (GET /health)

The server talks to the FastAPI service (env API_URL; default
http://api:8000 inside the compose network, http://localhost:8000 on the
host) and uses stdio transport: it is spawned by the MCP client.

Usage in MCP clients (stdio), run from the project directory:
  docker compose run --rm -T mcp
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from mcp.server.fastmcp import FastMCP

API_URL = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")

mcp = FastMCP("ratsinfo-search")


def api_request(method: str, path: str, body: dict | None = None) -> dict:
    """Call the REST API, return the parsed JSON body (raises on errors)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


@mcp.tool()
def search(
    query: str,
    limit: int = 10,
    mode: str = "hybrid",
    committee: str | list[str] | None = None,
    doc_type: str | list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    recency_boost: float = 0.0,
) -> str:
    """Search the council meeting documents of the city of Flensburg
    (Ratsinformationssystem).

    Args:
        query: Search query text (German works best, e.g. "Haushalt Kulturbüro").
        limit: Maximum number of hits (1-100, default 10).
        mode: "hybrid" (dense + sparse, RRF fusion, default), "lexical"
              (keyword/BM25 only) or "semantic" (embedding only).
        committee: Committee name(s) to filter by, e.g. "Hauptausschuss" or
                   ["Ratsversammlung", "Hauptausschuss"] (OR-combined).
        doc_type: Document type(s) to filter by: one of "session package",
                  "invitation", "agenda", "minutes", "protocol",
                  "resolution text", "resolution draft", "motion",
                  "info text", "objection note", "announcement",
                  "supplement", "amendment", "other" (list allowed, OR-combined).
        date_from: Earliest meeting date, YYYY-MM-DD.
        date_to: Latest meeting date, YYYY-MM-DD.
        recency_boost: 0.0 (off, default) to 1.0 (maximum); multiplies each
                       hit's score by (1 + boost * 2^(-age_days/90)).

    Returns:
        JSON with query, mode, count and a results array; each hit has
        score, text (chunk), chunk_index, document_url (source PDF),
        title, type and found_in (meeting contexts with committee and date).
    """
    body: dict = {"query": query, "limit": limit, "mode": mode,
                  "recency_boost": recency_boost}
    filters: dict = {}
    if committee:
        filters["committee"] = committee
    if doc_type:
        filters["type"] = doc_type
    if date_from:
        filters["date_from"] = date_from
    if date_to:
        filters["date_to"] = date_to
    if filters:
        body["filters"] = filters

    try:
        result = api_request("POST", "/search", body)
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:500]
        return json.dumps({"error": f"API error HTTP {err.code}: {detail}"})
    except urllib.error.URLError as err:
        return json.dumps({"error": f"API not reachable at {API_URL}: {err}"})

    # Keep the response compact: truncate the chunk texts
    for hit in result.get("results", []):
        text = hit.get("text") or ""
        hit["text"] = text[:1500] + ("…" if len(text) > 1500 else "")
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def health() -> str:
    """Check the status of the Ratsinfo API and the Qdrant instance.

    Returns JSON with the overall status ("ok" or "degraded") and the Qdrant
    version, or the connection error.
    """
    try:
        result = api_request("GET", "/health")
    except urllib.error.URLError as err:
        return json.dumps({"error": f"API not reachable at {API_URL}: {err}"})
    return json.dumps(result, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
