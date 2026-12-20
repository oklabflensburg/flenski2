"""Request/response models of the API (the public contract).

Single responsibility: describe and validate what clients may send;
no business logic lives here.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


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


class DigestRequest(BaseModel):
    """Request for POST /digest: generate the RSS digest(s) of a time
    window — the LLM work of the digest pipeline (research and
    translations), which only the API performs. The rss cron job
    (scripts/generate_rss.py) is the regular client; start/end allow it
    to regenerate a specific archived window (backfill)."""
    period: str = Field(pattern="^(daily|weekly|monthly)$",
                        description="Digest period; without start/end its "
                                    "calendar-aligned window is used "
                                    "(daily: yesterday, weekly: previous "
                                    "Mon–Sun, monthly: previous month)")
    start: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                              description="Explicit window start (YYYY-MM-DD); "
                                          "requires end. Used to regenerate "
                                          "archived windows.")
    end: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$",
                            description="Explicit window end (YYYY-MM-DD)")
    languages: list[str] = Field(
        default=["de", "da", "en", "fr", "ar", "uk"],
        description="Publish languages: the German research digest plus "
                    "its translations. 'de' alone skips the translations.")

    @field_validator("languages")
    @classmethod
    def _languages_known(cls, value: list[str]) -> list[str]:
        known = ("de", "da", "en", "fr", "ar", "uk")
        unknown = [lang for lang in value if lang not in known]
        if unknown:
            raise ValueError(f"unknown languages: {unknown}")
        if "de" not in value:
            raise ValueError("'de' is required (the research digest)")
        return value
