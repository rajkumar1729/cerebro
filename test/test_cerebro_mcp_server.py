from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.client.mcp.cerebro_server import MCPRuntime, create_cerebro_mcp_server


def _result(response) -> dict:
    assert response.status_code == 200, response.text
    data_line = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    return json.loads(data_line)["result"]


def test_streamable_http_exposes_cerebro_tools():
    mcp_server = create_cerebro_mcp_server(
        MCPRuntime(),
        streamable_http_path="/mcp",
    )
    mcp_app = mcp_server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(lifespan=lifespan)
    app.mount("/", mcp_app)
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        initialized = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        })
        assert initialized.status_code == 200, initialized.text
        session_id = initialized.headers["mcp-session-id"]
        session_headers = {**headers, "mcp-session-id": session_id}

        client.post("/mcp", headers=session_headers, json={
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        })
        listed = client.post("/mcp", headers=session_headers, json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        })

    names = {tool["name"] for tool in _result(listed)["tools"]}
    assert {
        "get_section",
        "get_note_sections",
        "get_vault_tree",
        "add_section_note",
        "get_overall_progress",
        "start_review_session",
        "submit_answer",
    }.issubset(names)


def test_app_requires_token_when_bound_to_non_loopback(monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("API_HOST", "0.0.0.0")
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    app = create_app()

    with pytest.raises(RuntimeError, match="MCP_AUTH_TOKEN is required"):
        with TestClient(app):
            pass


def test_app_rejects_mcp_requests_without_configured_token(monkeypatch):
    import app.main as main_module

    class FakeDB:
        def close(self):
            pass

    class FakeRepository:
        def __init__(self):
            self.db = FakeDB()

    class FakeReviewService:
        def __init__(self, _repo):
            pass

        def start_daily_scheduler(self):
            pass

        def stop_daily_scheduler(self):
            pass

    class FakeObsidianService:
        def __init__(self, note_repo):
            self.note_repo = note_repo

        def start_ingestion_worker(self):
            pass

        def stop_ingestion_worker(self):
            pass

        def sync_vault(self):
            return 0

        def handle_note_created(self, _path):
            pass

        def handle_note_modified(self, _path):
            pass

        def handle_note_deleted(self, _path):
            pass

        def handle_note_moved(self, _old, _new):
            pass

    class FakeObserver:
        def __init__(self, **_callbacks):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(main_module, "NoteRepository", FakeRepository)
    monkeypatch.setattr(main_module, "ReviewService", FakeReviewService)
    monkeypatch.setattr(main_module, "ObsidianService", FakeObsidianService)
    monkeypatch.setattr(main_module, "VaultObserver", FakeObserver)
    monkeypatch.setenv("API_HOST", "127.0.0.1")
    monkeypatch.setenv("MCP_AUTH_TOKEN", "test-token")

    app = main_module.create_app()
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert client.get("/health").status_code == 200
        denied = client.get("/mcp", headers={"accept": "text/event-stream"})

    assert denied.status_code == 401
