"""Gemini embeddings client for document indexing and semantic search."""

from __future__ import annotations

from typing import Any, List

from google import genai
from google.genai import types

from app.config import AppSettings
from app.logging_config import get_logger

logger = get_logger(__name__)


class GeminiEmbeddingClient:
    """Generate document/query embeddings through the Gemini API."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        settings = AppSettings().llm
        self.api_key = api_key or settings.gemini_api_key
        self.model = model or settings.gemini_embedding_model
        if not self.api_key:
            raise RuntimeError(
                "GEMINI_API_KEY is required when EMBEDDING_PROVIDER=gemini"
            )
        self.client = genai.Client(api_key=self.api_key)
        logger.info(
            "Gemini embedding client initialized | model=%s | api_key_configured=true",
            self.model,
        )

    @staticmethod
    def _values(response: Any) -> List[float]:
        embeddings = getattr(response, "embeddings", None)
        if not embeddings:
            raise RuntimeError("Gemini returned no embedding values")
        values = getattr(embeddings[0], "values", None)
        if not values:
            raise RuntimeError("Gemini returned an empty embedding")
        return [float(value) for value in values]

    def _embed(self, text: str, task_type: str) -> List[float]:
        if not text or not text.strip():
            raise ValueError("Cannot embed empty text")
        logger.debug(
            "Gemini embedding request started | model=%s | task_type=%s | text_chars=%s",
            self.model, task_type, len(text),
        )
        try:
            response = self.client.models.embed_content(
                model=self.model,
                contents=text,
                config=types.EmbedContentConfig(task_type=task_type),
            )
            values = self._values(response)
            logger.debug(
                "Gemini embedding request succeeded | model=%s | dimensions=%s",
                self.model, len(values),
            )
            return values
        except Exception:
            logger.exception(
                "Gemini embedding request failed | model=%s | task_type=%s | text_chars=%s",
                self.model, task_type, len(text),
            )
            raise

    def get_document_embedding(self, text: str) -> List[float]:
        return self._embed(text, "RETRIEVAL_DOCUMENT")

    def get_query_embedding(self, query: str) -> List[float]:
        return self._embed(query, "RETRIEVAL_QUERY")

    def get_document_embeddings(self, texts: List[str]) -> List[List[float]]:
        return [self.get_document_embedding(text) for text in texts]

    def get_query_embeddings(self, queries: List[str]) -> List[List[float]]:
        return [self.get_query_embedding(query) for query in queries]
