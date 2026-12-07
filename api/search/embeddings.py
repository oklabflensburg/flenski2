"""Query embedding providers: dense (Mistral) and sparse (BM25).

Both providers share the `QueryEmbedder` interface (a query string goes
in, a vector comes out) so the search service depends on the abstraction,
not on a concrete vendor (Liskov / dependency inversion). Both are lazy:
the BM25 model downloads its config and the Mistral client needs an API
key only on first use.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from mistralai.client import Mistral


class EmbeddingError(Exception):
    """An embedding provider failed; str() yields the full HTTP detail
    message ("<source> embedding error: <cause>")."""

    def __init__(self, source: str, cause: Exception) -> None:
        super().__init__(f"{source} embedding error: {cause}")
        self.source = source
        self.cause = cause


class QueryEmbedder(Protocol):
    """Interface implemented by every embedding provider."""

    def embed_query(self, query: str) -> Any: ...


@dataclass(frozen=True)
class DenseEmbedding:
    """Dense query vector plus the Mistral token usage of the request
    (recorded in the request log for the statistics dashboard)."""

    vector: list[float]
    prompt_tokens: int | None


class DenseEmbedder:
    """Mistral mistral-embed: query text -> dense vector."""

    def __init__(self, api_key: str, model: str) -> None:
        self._api_key = api_key
        self._model = model
        self._client: Mistral | None = None

    def _client_or_raise(self) -> Mistral:
        if self._client is None:
            if not self._api_key:
                raise RuntimeError("MISTRAL_API_KEY is not set")
            self._client = Mistral(api_key=self._api_key)
        return self._client

    def embed_query(self, query: str) -> DenseEmbedding:
        try:
            response = self._client_or_raise().embeddings.create(
                model=self._model, inputs=[query])
        except Exception as err:
            raise EmbeddingError("Mistral", err) from err
        tokens = getattr(getattr(response, "usage", None), "prompt_tokens", None)
        return DenseEmbedding(vector=response.data[0].embedding, prompt_tokens=tokens)


class SparseEmbedder:
    """fastembed BM25: query text -> sparse term-frequency vector
    (the IDF weighting happens inside Qdrant)."""

    def __init__(self, language: str) -> None:
        self._language = language
        self._model = None

    def embed_query(self, query: str) -> dict:
        try:
            if self._model is None:
                from fastembed import SparseTextEmbedding
                self._model = SparseTextEmbedding(
                    model_name="Qdrant/bm25",
                    language=self._language,
                )
            sparse = next(self._model.query_embed(query))
            return {"indices": sparse.indices.tolist(),
                    "values": sparse.values.tolist()}
        except Exception as err:
            raise EmbeddingError("BM25", err) from err
