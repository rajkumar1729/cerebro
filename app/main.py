"""Cerebro FastAPI application."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI

from app.client.mcp.http_integration import create_cerebro_mcp_integration
from app.client.watcher.observer import VaultObserver
from app.logging_config import setup_logging
from app.repository.note_repository import NoteRepository
from app.router import review, search
from app.service.obsidian_service import ObsidianService
from app.service.review_service import ReviewService

logger = setup_logging()


def create_app() -> FastAPI:
    setup_logging()
    mcp = create_cerebro_mcp_integration()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        api_host = os.getenv("API_HOST", "127.0.0.1")
        mcp.validate_api_host(api_host)
        logger.info("Initializing PostgreSQL schema on application startup...")
        repo = NoteRepository()
        review_service = ReviewService(repo)
        obsidian_service: ObsidianService | None = None
        vault_observer: VaultObserver | None = None
        try:
            obsidian_service = ObsidianService(note_repo=repo)
            mcp.set_services(repo, review_service, obsidian_service)
            app.state.note_repo = repo
            app.state.review_service = review_service
            app.state.obsidian_service = obsidian_service

            obsidian_service.start_ingestion_worker()
            logger.info("Starting VaultObserver for automated Obsidian note tracking...")
            vault_observer = VaultObserver(
                on_created_callback=obsidian_service.handle_note_created,
                on_modified_callback=obsidian_service.handle_note_modified,
                on_deleted_callback=obsidian_service.handle_note_deleted,
                on_moved_callback=obsidian_service.handle_note_moved,
            )
            vault_observer.start()
            logger.info("Vault observer started successfully")
            try:
                obsidian_service.sync_vault()
            except Exception:
                logger.exception("Initial vault reconciliation failed")

            review_service.start_daily_scheduler()
            logger.info("PostgreSQL schema initialization complete.")

            async with mcp.lifespan():
                yield
        except Exception:
            logger.exception("Application startup or runtime failed")
            raise
        finally:
            mcp.clear_services()
            if vault_observer:
                logger.info("Stopping Vault observer...")
                try:
                    vault_observer.stop()
                    logger.info("Vault observer stopped successfully.")
                except Exception:
                    logger.exception("Error stopping Vault observer")
            if obsidian_service:
                obsidian_service.stop_ingestion_worker()
            review_service.stop_daily_scheduler()
            repo.db.close()

    app = FastAPI(
        title="Cerebro API",
        version="0.1.0",
        description=(
            "PostgreSQL + Obsidian + configured LLM endpoints for active-recall review. "
            "Use /docs for Swagger UI."
        ),
        lifespan=lifespan,
    )

    app.include_router(review.router)
    app.include_router(search.router)

    @app.get("/", tags=["health"])
    def root() -> dict[str, str]:
        return {
            "service": "cerebro-api",
            "docs": "/docs",
            "health": "/health",
        }

    @app.get("/health", tags=["health"])
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "cerebro"}

    mcp.install(app)
    return app


app = create_app()


def main() -> None:
    host = os.getenv("API_HOST", "127.0.0.1")
    port = int(os.getenv("API_PORT", "8000"))
    import uvicorn

    uvicorn.run("app.main:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
