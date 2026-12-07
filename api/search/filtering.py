"""Translation of API search filters into Qdrant payload filters and
score post-processing (recency boost).

Single responsibility: everything between the validated request models
and the raw Qdrant filter/score semantics. Committee and meeting date
live inside the found_in array of meeting contexts, so they use
Qdrant's `nested` condition (dot notation does not match through arrays
of objects). Multiple values within one field are OR-combined.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from ..schemas import SearchFilters


def _as_list(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def build_qdrant_filter(filters: SearchFilters) -> dict | None:
    """Translate the search filters into a Qdrant payload filter
    (None when no filter is active)."""
    if filters.is_empty():
        return None
    committees = _as_list(filters.committee)
    types = _as_list(filters.type)
    must = []
    if committees:
        must.append({
            "nested": {
                "key": "found_in",
                "filter": {"should": [{"key": "committee", "match": {"value": c}}
                                       for c in committees]},
            }
        })
    if types:
        must.append({"should": [{"key": "type", "match": {"value": t}} for t in types]})
    if filters.date_from or filters.date_to:
        range_clause: dict[str, str] = {}
        if filters.date_from:
            range_clause["gte"] = filters.date_from
        if filters.date_to:
            range_clause["lte"] = filters.date_to
        must.append({
            "nested": {
                "key": "found_in",
                "filter": {"must": [{"key": "meeting_date", "range": range_clause}]},
            }
        })
    return {"must": must}


class RecencyBooster:
    """Re-ranks hits by their meeting date: each score is multiplied by
    (1 + boost * 2^(-age_days/90)) based on the newest meeting date in
    the hit's found_in contexts, then the list is sorted by the boosted
    score and cut to the requested limit."""

    HALF_LIFE_DAYS = 90

    def rerank(self, hits: list[dict[str, Any]], boost: float,
               limit: int, today: dt.date) -> list[dict[str, Any]]:
        for hit in hits:
            hit["base_score"] = hit["score"]
            dates = [ctx.get("meeting_date") for ctx in hit.get("found_in", [])]
            dates = [d for d in dates if d]
            factor = 0.0
            if dates:
                newest = max(dt.date.fromisoformat(d) for d in dates)
                age_days = max((today - newest).days, 0)
                factor = 0.5 ** (age_days / self.HALF_LIFE_DAYS)
            hit["score"] = hit["score"] * (1 + boost * factor)
        hits.sort(key=lambda hit: hit["score"], reverse=True)
        return hits[:limit]
