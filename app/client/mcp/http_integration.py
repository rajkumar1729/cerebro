"""FastAPI integration for Cerebro's Streamable HTTP MCP server."""

from __future__ import annotations

import hmac
import ipaddress
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response

from app.client.mcp.cerebro_server import (
    MCPRuntime,
    create_cerebro_mcp_server,
)
from app.config import AppSettings, mcp_config
from app.repository.note_repository import NoteRepository
from app.service.obsidian_service import ObsidianService
from app.service.review_service import ReviewService


class CerebroMCPIntegration:
    def __init__(self, settings: mcp_config):
        self.settings = settings
        self.path = "/" + settings.mcp_http_path.strip("/")
        if self.path == "/":
            raise ValueError("MCP_HTTP_PATH must be a non-root path")

        self.runtime = MCPRuntime()
        server = create_cerebro_mcp_server(
            self.runtime,
            streamable_http_path=self.path,
        )
        self.http_app = server.streamable_http_app()

    def set_services(
        self,
        note_repo: NoteRepository,
        review_service: ReviewService,
        obsidian_service: ObsidianService,
    ) -> None:
        self.runtime.note_repo = note_repo
        self.runtime.review_service = review_service
        self.runtime.obsidian_service = obsidian_service

    def clear_services(self) -> None:
        self.runtime.note_repo = None
        self.runtime.review_service = None
        self.runtime.obsidian_service = None

    def validate_api_host(self, api_host: str) -> None:
        if not self.settings.mcp_auth_token and not self._is_loopback_host(api_host):
            raise RuntimeError(
                "MCP_AUTH_TOKEN is required when API_HOST is not loopback. "
                "Set a random MCP_AUTH_TOKEN before exposing the server."
            )

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async with self.http_app.router.lifespan_context(self.http_app):
            yield

    def install(self, app: FastAPI) -> None:
        @app.middleware("http")
        async def authenticate_mcp(request: Request, call_next) -> Response:
            request_path = request.url.path.rstrip("/") or "/"
            if request_path == self.path or request_path.startswith(self.path + "/"):
                expected = self.settings.mcp_auth_token
                if expected:
                    authorization = request.headers.get("authorization", "")
                    scheme, _, supplied = authorization.partition(" ")
                    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied, expected):
                        return JSONResponse(
                            status_code=401,
                            content={"detail": "A valid MCP bearer token is required."},
                            headers={"WWW-Authenticate": "Bearer"},
                        )
            return await call_next(request)

        app.mount("/", self.http_app, name="mcp")

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        if host.lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False


def create_cerebro_mcp_integration() -> CerebroMCPIntegration:
    return CerebroMCPIntegration(AppSettings().mcp)
