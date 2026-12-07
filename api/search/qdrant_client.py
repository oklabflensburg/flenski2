"""Thin client for the Qdrant REST API.

Single responsibility: the HTTP conversation with one Qdrant instance
(transport, health check, point count, query search) plus the domain
exceptions the routes translate into HTTP status codes. No knowledge of
search modes, filters or the request models.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class QdrantUnavailableError(Exception):
    """The Qdrant instance could not be reached at all."""


class CollectionMissingError(Exception):
    """The configured collection does not exist (yet)."""

    def __init__(self, collection: str) -> None:
        super().__init__(f"Collection '{collection}' is missing")
        self.collection = collection


class QdrantQueryError(Exception):
    """Qdrant answered with an unexpected HTTP error status."""

    def __init__(self, status: int, body: dict) -> None:
        super().__init__(f"HTTP {status} {body}")
        self.status = status
        self.body = body


class QdrantClient:
    """Talks to exactly one Qdrant instance and collection."""

    def __init__(self, base_url: str, collection: str, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.collection = collection
        self.timeout = timeout

    def request(self, method: str, path: str,
                payload: dict | None = None) -> tuple[int, dict]:
        """Send a request to the Qdrant REST API, return (status, JSON body).
        Raises QdrantUnavailableError when the instance is unreachable."""
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
                return resp.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read())
            except json.JSONDecodeError:
                return err.code, {}
        except urllib.error.URLError as err:
            raise QdrantUnavailableError(str(err)) from err

    def health(self) -> dict:
        """Ping the Qdrant instance; never raises, returns an up/down dict."""
        try:
            status, body = self.request("GET", "")
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            return {
                "status": "up",
                "version": body.get("version"),
            }
        except (QdrantUnavailableError, RuntimeError, json.JSONDecodeError) as err:
            return {
                "status": "down",
                "url": self.base_url,
                "error": str(err),
            }

    def points_count(self) -> int | None:
        """Live point count of the collection, None when unreachable."""
        try:
            status, body = self.request("GET", f"/collections/{self.collection}")
        except QdrantUnavailableError:
            return None
        if status != 200:
            return None
        return body.get("result", {}).get("points_count")

    def query_points(self, query_body: dict) -> list[dict[str, Any]]:
        """Run a /points/query search and return the raw point list.
        Raises CollectionMissingError, QdrantQueryError or
        QdrantUnavailableError."""
        status, body = self.request(
            "POST", f"/collections/{self.collection}/points/query", query_body)
        if status == 404:
            raise CollectionMissingError(self.collection)
        if status not in (200, 201):
            raise QdrantQueryError(status, body)
        return body.get("result", {}).get("points", [])
