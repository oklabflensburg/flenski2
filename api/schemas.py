"""Request/response models of the API (the public contract).

Single responsibility: describe and validate what clients may send;
no business logic lives here.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class SearchFilters(BaseModel):
    """Payload filters applied to the search. Each field accepts one value or
    a list of values (values within one field are OR-combined)."""
    committee: str | list[str] | None = Field(default=None, description="Committee/body name(s) (found_in.committee)")
    type: str | list[str] | None = Field(default=None, description="Document type(s), e.g. 'resolution draft'")
    date_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                                  description="Earliest meeting date (YYYY-MM-DD)")
    date_to: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                                description="Latest meeting date (YYYY-MM-DD)")

    def is_empty(self) -> bool:
        return not (self.committee or self.type or self.date_from or self.date_to)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000, description="Search query text")
    limit: int = Field(default=10, ge=1, le=100, description="Maximum number of hits")
    mode: str = Field(default="hybrid", pattern="^(hybrid|lexical|semantic)$",
                      description="Search mode: hybrid (dense + sparse, RRF), "
                                   "lexical (sparse/BM25 only) or semantic (dense only)")
    filters: SearchFilters = Field(default=SearchFilters(), description="Payload filters")
    recency_boost: float = Field(default=0.0, ge=0.0, le=1.0,
                                 description="Boost newer documents: 0 = off, 1 = maximum. "
                                             "The newest meeting date of each hit is weighted "
                                             "with an exponential decay (90-day half-life) and "
                                             "the score is multiplied by (1 + boost * factor)")


class TrackItem(BaseModel):
    """Report of a request handled by another service (Flenski chat,
    ingest pipeline). Chat questions themselves are not transmitted -
    only that a chat turn happened, its duration, how many tool searches
    it triggered and the Mistral token usage it caused."""
    kind: str = Field(pattern="^(chat|ingest)$", description="Request type: 'chat' or 'ingest'")
    status: int = Field(default=200, description="HTTP status of the chat turn / ingest run")
    duration_ms: int | None = Field(default=None, ge=0, description="Duration in milliseconds")
    results: int | None = Field(default=None, ge=0, description="Chat: number of tool searches. Ingest: number of processed documents")
    query: str | None = Field(default=None, max_length=200, description="Short description (ingest run summary)")
    tokens_prompt: int | None = Field(default=None, ge=0, description="Mistral prompt tokens used")
    tokens_completion: int | None = Field(default=None, ge=0, description="Mistral completion tokens used")
