"""Semantic search over indexed Markdown sections."""
from fastapi import APIRouter, HTTPException, Query

from app.client.embedding.ollama_embedder import OllamaEmbeddingClient
from app.client.embedding.mlx_embedder import MLXEmbeddingClient
from app.client.embedding.gemini_embedder import GeminiEmbeddingClient
from app.config import AppSettings
from app.repository.note_repository import NoteRepository

router = APIRouter(prefix="/search", tags=["Semantic search"])


@router.get("")
def search_sections(q: str = Query(min_length=2), limit: int = Query(default=10, ge=1, le=50)) -> list[dict]:
    repo = NoteRepository()
    try:
        settings = AppSettings().llm
        if settings.embedding_provider.lower() == "mlx":
            embedder = MLXEmbeddingClient(
                settings.mlx_embedding_model_path,
                batch_size=settings.mlx_embedding_batch_size,
                max_length=settings.mlx_embedding_max_length,
            )
        elif settings.embedding_provider.lower() == "gemini":
            embedder = GeminiEmbeddingClient()
        else:
            embedder = OllamaEmbeddingClient()
        embedding = embedder.get_query_embedding(q)
        results = repo.search_similar_sections(embedding, limit=limit)
        for row in results:
            row.pop("embedding", None)
        return results
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Semantic search unavailable: {exc}") from exc
    finally:
        repo.db.close()
