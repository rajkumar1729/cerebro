"""Local stdio MCP bridge to Cerebro's Streamable HTTP MCP endpoint."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.server import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server
from mcp.types import AnyUrl

from app.config import AppSettings
from app.logging_config import get_logger

logger = get_logger(__name__)


class StreamableHTTPBridge:
    def __init__(self, url: str, token: str = ""):
        self.url = url
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.client: ClientSession | None = None
        self.server = Server(
            "Cerebro local bridge",
            instructions="Forwards local stdio MCP requests to Cerebro's Streamable HTTP MCP server.",
            lifespan=self._lifespan,
        )
        self._register_handlers()

    @asynccontextmanager
    async def _lifespan(self, _server: Server):
        async with streamablehttp_client(self.url, headers=self.headers) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                self.client = client
                try:
                    yield {}
                finally:
                    self.client = None

    def _upstream(self) -> ClientSession:
        if self.client is None:
            raise RuntimeError("Cerebro HTTP MCP server is not connected")
        return self.client

    def _register_handlers(self) -> None:
        @self.server.list_tools()
        async def list_tools():
            return (await self._upstream().list_tools()).tools

        @self.server.call_tool()
        async def call_tool(name: str, arguments: dict[str, Any] | None = None):
            return await self._upstream().call_tool(name, arguments)

        @self.server.list_resources()
        async def list_resources():
            return (await self._upstream().list_resources()).resources

        @self.server.read_resource()
        async def read_resource(uri: AnyUrl) -> list[ReadResourceContents]:
            result = await self._upstream().read_resource(uri)
            return [
                ReadResourceContents(
                    content=content.text if hasattr(content, "text") else content.blob,
                    mime_type=content.mimeType,
                    meta=content.meta,
                )
                for content in result.contents
            ]

        @self.server.list_prompts()
        async def list_prompts():
            return (await self._upstream().list_prompts()).prompts

        @self.server.get_prompt()
        async def get_prompt(name: str, arguments: dict[str, str] | None = None):
            return await self._upstream().get_prompt(name, arguments)

    async def run(self) -> None:
        async with stdio_server() as (read, write):
            await self.server.run(
                read,
                write,
                self.server.create_initialization_options(),
            )


def main() -> None:
    settings = AppSettings().mcp
    bridge = StreamableHTTPBridge(settings.mcp_http_url, settings.mcp_auth_token)
    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        logger.info("Cerebro stdio bridge stopped")

