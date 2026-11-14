"""MLX embedding client for local Apple Silicon embedding models.

This client intentionally mirrors :class:`OllamaEmbeddingClient` so it can be
used by note ingestion and semantic search without changing their behavior.
The MLX dependencies are imported lazily because they are Apple Silicon-only
in normal deployments and should not be required by the Ollama/Docker path.
"""

from __future__ import annotations

import math
import threading
from pathlib import Path
from typing import Any, Dict, List

from app.logging_config import setup_logging

logger = setup_logging()


class MLXEmbeddingClient:
    """Generate document/query embeddings with an MLX embedding model."""

    def __init__(
        self,
        model_path: str,
        *,
        batch_size: int = 32,
        max_length: int = 512,
        document_prefix: str = "",
        query_prefix: str = "",
    ):
        if not model_path or not model_path.strip():
            raise ValueError("MLX embedding model path is required")
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if max_length < 1:
            raise ValueError("max_length must be at least 1")

        self.model = model_path
        self.model_path = Path(model_path).expanduser()
        self.batch_size = batch_size
        self.max_length = max_length
        self.document_prefix = document_prefix
        self.query_prefix = query_prefix
        self._model: Any | None = None
        self._tokenizer: Any | None = None
        self._load_lock = threading.Lock()

    def _load(self) -> tuple[Any, Any]:
        """Load the MLX model once, on first embedding request."""
        if self._model is not None and self._tokenizer is not None:
            return self._model, self._tokenizer

        with self._load_lock:
            if self._model is not None and self._tokenizer is not None:
                return self._model, self._tokenizer

            if not self.model_path.exists():
                raise FileNotFoundError(f"MLX embedding model not found: {self.model_path}")

            try:
                from mlx_embeddings import load
            except ImportError as exc:
                raise RuntimeError(
                    "MLX embeddings are unavailable. Install mlx-embeddings on Apple Silicon."
                ) from exc

            logger.info("Loading MLX embedding model from %s", self.model_path)
            self._model, self._tokenizer = load(str(self.model_path))
            return self._model, self._tokenizer

    @staticmethod
    def _to_embedding_list(value: Any) -> List[float]:
        """Convert an MLX array or compatible value to a Python float list."""
        try:
            import mlx.core as mx

            mx.eval(value)
        except ImportError as exc:
            raise RuntimeError("MLX is required to materialize embeddings") from exc

        values = value.tolist() if hasattr(value, "tolist") else value
        if not values:
            raise RuntimeError("MLX returned an empty embedding")
        return [float(item) for item in values]

    def _format_input(self, text: str, *, is_query: bool) -> str:
        prefix = self.query_prefix if is_query else self.document_prefix
        return f"{prefix}{text.strip()}" if prefix else text.strip()

    def _embed_many(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []

        model, tokenizer = self._load()
        try:
            from mlx_embeddings import generate
        except ImportError as exc:
            raise RuntimeError(
                "MLX embeddings are unavailable. Install mlx-embeddings on Apple Silicon."
            ) from exc

        embeddings: List[List[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start:start + self.batch_size]
            output = generate(
                model,
                tokenizer,
                texts=batch,
                max_length=self.max_length,
                padding=True,
                truncation=True,
            )
            values = output.text_embeds if hasattr(output, "text_embeds") else output
            try:
                import mlx.core as mx

                mx.eval(values)
            except ImportError as exc:
                raise RuntimeError("MLX is required to materialize embeddings") from exc

            batch_values = values.tolist() if hasattr(values, "tolist") else values
            if not batch_values:
                raise RuntimeError("MLX returned no embeddings")
            if len(batch) == 1 and batch_values and isinstance(batch_values[0], (int, float)):
                batch_values = [batch_values]
            embeddings.extend([[float(item) for item in row] for row in batch_values])

        if len(embeddings) != len(texts):
            raise RuntimeError(
                f"MLX returned {len(embeddings)} embeddings for {len(texts)} inputs"
            )
        return embeddings

    def get_document_embedding(self, text: str) -> List[float]:
        """Generate one embedding for a document/section."""
        try:
            return self._embed_many([self._format_input(text, is_query=False)])[0]
        except Exception as exc:
            logger.error("Error generating MLX document embedding: %s", exc)
            raise

    def get_query_embedding(self, query: str) -> List[float]:
        """Generate one embedding for a semantic-search query."""
        try:
            return self._embed_many([self._format_input(query, is_query=True)])[0]
        except Exception as exc:
            logger.error("Error generating MLX query embedding: %s", exc)
            raise

    def get_document_embeddings(self, texts: List[str]) -> List[List[float]]:
        """Generate embeddings for multiple documents."""
        formatted = [self._format_input(text, is_query=False) for text in texts]
        return self._embed_many(formatted)

    def get_query_embeddings(self, queries: List[str]) -> List[List[float]]:
        """Generate embeddings for multiple search queries."""
        formatted = [self._format_input(query, is_query=True) for query in queries]
        return self._embed_many(formatted)

    def embedding_similarity(self, embedding1: List[float], embedding2: List[float]) -> float:
        """Compute cosine similarity between two embeddings."""
        if not embedding1 or not embedding2 or len(embedding1) != len(embedding2):
            return 0.0

        dot_product = sum(a * b for a, b in zip(embedding1, embedding2))
        magnitude1 = math.sqrt(sum(a * a for a in embedding1))
        magnitude2 = math.sqrt(sum(b * b for b in embedding2))
        if magnitude1 == 0.0 or magnitude2 == 0.0:
            return 0.0

        similarity = dot_product / (magnitude1 * magnitude2)
        return max(-1.0, min(1.0, similarity))

    def evaluate_subtopic_similarity(
        self, old_embedding: List[float], new_embedding: List[float]
    ) -> Dict[str, Any]:
        """Return the same mastery-demotion recommendation as the Ollama client."""
        sim = self.embedding_similarity(old_embedding, new_embedding)
        if sim >= 0.85:
            return {"similarity": sim, "demotion_steps": 0, "action": "KEEP"}
        if sim >= 0.70:
            return {"similarity": sim, "demotion_steps": 1, "action": "DEMOTE_1"}
        if sim >= 0.55:
            return {"similarity": sim, "demotion_steps": 2, "action": "DEMOTE_2"}
        return {"similarity": sim, "demotion_steps": 999, "action": "RESET"}

