"""MCP tools exposing Cerebro's existing review, vault, and progress services."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from app.repository.note_repository import NoteRepository
from app.service.obsidian_service import ObsidianService
from app.service.review_service import ReviewService

STAGE_NAMES = (
    "novice", "apprentice", "practitioner", "adept",
    "scholar", "expert", "master",
)
MCP_REVIEW_CLIENT_ID = -1


@dataclass
class MCPRuntime:
    note_repo: NoteRepository | None = None
    review_service: ReviewService | None = None
    obsidian_service: ObsidianService | None = None

    def services(self) -> tuple[NoteRepository, ReviewService, ObsidianService]:
        if self.note_repo is None or self.review_service is None or self.obsidian_service is None:
            raise RuntimeError("Cerebro services are not ready")
        return self.note_repo, self.review_service, self.obsidian_service


def _json_value(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {
            key: _json_value(item)
            for key, item in value.items()
            if key != "embedding"
        }
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    return value


def _topic_summary(section: dict) -> dict:
    keys = (
        "section_id", "note_id", "note_title", "note_topic", "file_path",
        "heading", "review_stage", "mastery_score", "next_review_date",
        "review_count", "interval_days",
    )
    return _json_value({key: section[key] for key in keys if key in section})


def _safe_questions(questions: list[dict]) -> list[dict]:
    return [
        _json_value({
            key: value for key, value in question.items()
            if key not in {"answer", "explanation"}
        })
        for question in questions
    ]


def create_cerebro_mcp_server(
    runtime: MCPRuntime,
    *,
    streamable_http_path: str = "/",
) -> FastMCP:
    server = FastMCP(
        "Cerebro",
        streamable_http_path=streamable_http_path,
        instructions=(
            "Cerebro manages active-recall review for an Obsidian vault. "
            "Use get_vault_tree to discover notes, get_note_sections to find section IDs, "
            "and get_section to read source material. Use add_section_note to append a "
            "callout without changing heading structure. "
            "Question-listing tools hide answers; use submit_answer to evaluate them."
        ),
    )
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False)

    @server.tool(description="Reconcile the Obsidian vault and prepare today's review questions.")
    def refresh_vault() -> dict[str, Any]:
        _, review, obsidian = runtime.services()
        indexed = obsidian.sync_vault()
        stage = review.prepare_daily_stage()
        progress = review.get_daily_progress_for_today()
        return _json_value({
            "indexed_or_updated_notes": indexed,
            "daily_stage": stage,
            "progress": progress,
        })

    @server.tool(description="Return sections due or still pending in today's review.")
    def get_today_topics() -> list[dict[str, Any]]:
        _, review, _ = runtime.services()
        return [_topic_summary(row) for row in review.get_due_reviews_for_today()]

    @server.tool(description="Return today's questions without correct answers or explanations.")
    def get_today_questions() -> list[dict[str, Any]]:
        _, review, _ = runtime.services()
        return _json_value(review.get_daily_questions_for_today())

    @server.tool(description="Return today's question-generation and review progress.")
    def get_review_status() -> dict[str, Any]:
        _, review, _ = runtime.services()
        return _json_value(review.get_daily_stage_status_for_today())

    @server.tool(description="Start or resume a due section review session.")
    def start_review_session(section_id: int) -> dict[str, Any]:
        _, review, _ = runtime.services()
        result = review.start_section_review(MCP_REVIEW_CLIENT_ID, section_id)
        return _json_value({
            "session_id": result["session_id"],
            "daily_stage_id": result["daily_stage_id"],
            "section": _topic_summary(result["section"]),
            "questions": _safe_questions(result["questions"]),
            "answered_question_ids": sorted(result["answered_ids"]),
        })

    @server.tool(
        description="Get a review session's questions and answered state without answer keys.",
        annotations=read_only,
    )
    def get_review_session(session_id: int) -> dict[str, Any]:
        _, review, _ = runtime.services()
        return _json_value(review.get_session_state(session_id))

    @server.tool(description="Submit an answer to a review question.")
    def submit_answer(
        session_id: int,
        question_id: int,
        user_answer: str | list[str],
    ) -> dict[str, Any]:
        _, review, _ = runtime.services()
        result = review.submit_session_answer(session_id, question_id, user_answer)
        result.pop("reference_answer", None)
        return _json_value(result)

    @server.tool(description="Complete a section review after all its questions are answered.")
    def complete_review_session(session_id: int) -> dict[str, Any]:
        repo, review, _ = runtime.services()
        state = review.get_session_state(session_id)
        session = state["session"]
        section = repo.fetch_section(session["section_id"])
        if section is None:
            raise ValueError(f"Section {session['section_id']} not found")
        return _json_value(review.finish_section_review(
            session_id,
            session["section_id"],
            section["heading"],
            state["answers"],
        ))

    @server.tool(description="Search indexed note sections by semantic similarity.", annotations=read_only)
    def search_sections(query: str, limit: int = 10) -> list[dict[str, Any]]:
        repo, _, obsidian = runtime.services()
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        embedding = obsidian.ollama_embedder.get_query_embedding(query)
        return _json_value(repo.search_similar_sections(embedding, limit=limit))

    @server.tool(description="Reconcile Markdown notes in the configured vault.")
    def sync_vault() -> dict[str, int]:
        _, _, obsidian = runtime.services()
        return {"indexed_or_updated_notes": obsidian.sync_vault()}

    @server.tool(description="Fetch the current source content and review metadata for a section.", annotations=read_only)
    def get_section(section_id: int) -> dict[str, Any]:
        _, _, obsidian = runtime.services()
        return _json_value(obsidian.get_section_content(section_id))

    @server.tool(
        description="List section IDs and headings for a vault-relative Markdown note.",
        annotations=read_only,
    )
    def get_note_sections(file_path: str) -> dict[str, Any]:
        _, _, obsidian = runtime.services()
        return _json_value(obsidian.get_note_sections(file_path))

    @server.tool(
        description="List visible Markdown notes and folders beneath a vault-relative path.",
        annotations=read_only,
    )
    def get_vault_tree(path: str = "", max_depth: int = 3) -> dict[str, Any]:
        _, _, obsidian = runtime.services()
        return _json_value(obsidian.get_vault_tree(path, max_depth))

    @server.tool(description="Append a blockquote callout to a section without changing its headings.")
    def add_section_note(section_id: int, note_text: str) -> dict[str, Any]:
        _, _, obsidian = runtime.services()
        return _json_value(obsidian.add_section_note(section_id, note_text))

    @server.tool(description="Summarize active notes, due sections, completed reviews, and mastery stages.", annotations=read_only)
    def get_overall_progress() -> dict[str, Any]:
        repo, _, _ = runtime.services()
        progress = repo.fetch_overall_progress()
        counts = progress.get("topics_by_stage", {})
        progress["topics_by_stage"] = {
            stage: counts.get(stage, 0) for stage in STAGE_NAMES
        }
        return _json_value(progress)

    @server.tool(description="Return the number of active topics at each mastery stage.", annotations=read_only)
    def get_stage_progress() -> dict[str, int]:
        repo, _, _ = runtime.services()
        counts = repo.fetch_overall_progress().get("topics_by_stage", {})
        return {stage: counts.get(stage, 0) for stage in STAGE_NAMES}

    @server.resource(
        "cerebro://progress",
        name="Cerebro progress",
        description="Current active-topic counts, review totals, and mastery stages.",
        mime_type="application/json",
    )
    def progress_resource() -> str:
        repo, _, _ = runtime.services()
        progress = repo.fetch_overall_progress()
        counts = progress.get("topics_by_stage", {})
        progress["topics_by_stage"] = {
            stage: counts.get(stage, 0) for stage in STAGE_NAMES
        }
        return json.dumps(_json_value(progress), ensure_ascii=False)

    @server.resource(
        "cerebro://review/today",
        name="Today's Cerebro review",
        description="Today's due topics and locked questions without answer keys.",
        mime_type="application/json",
    )
    def today_resource() -> str:
        _, review, _ = runtime.services()
        return json.dumps(_json_value({
            "topics": [_topic_summary(row) for row in review.get_due_reviews_for_today()],
            "questions": review.get_daily_questions_for_today(),
        }), ensure_ascii=False)

    @server.prompt(
        name="cerebro_review",
        description="Conduct one complete active-recall review session with Cerebro.",
    )
    def cerebro_review_prompt(section_id: int) -> str:
        return (
            f"Review section {section_id} using Cerebro. Start or resume it with "
            "start_review_session, ask the learner each returned question without revealing "
            "answers, submit each response with submit_answer, and finish with "
            "complete_review_session. If the learner asks for context, fetch the source with "
            "get_section. Never invent answers or expose hidden answer keys."
        )

    return server
