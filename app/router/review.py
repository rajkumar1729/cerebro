"""FastAPI router for Review APIs (Today's reviews, review submission, refresh)."""
from __future__ import annotations

from typing import List, Dict, Any, Iterator
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.service.review_service import ReviewService
from app.service.obsidian_service import ObsidianService
from app.repository.note_repository import NoteRepository

router = APIRouter(
    prefix="/review",
    tags=["Review API"]
)


def get_review_service() -> Iterator[ReviewService]:
    """Dependency provider for ReviewService."""
    note_repo = NoteRepository()
    try:
        yield ReviewService(note_repo=note_repo)
    finally:
        note_repo.db.close()


class StartSessionRequest(BaseModel):
    client_id: int = Field(..., description="Client/user identifier; authorization is not enabled yet")
    section_id: int


class SubmitSessionAnswerRequest(BaseModel):
    question_id: int
    user_answer: str | list[str]


class CompleteSessionRequest(BaseModel):
    section_id: int | None = None


@router.get("/today", response_model=List[Dict[str, Any]])
def get_today_review(review_service: ReviewService = Depends(get_review_service)) -> List[Dict[str, Any]]:
    """
    Fetch all subtopics/sections scheduled for review today.
    """
    return review_service.get_due_reviews_for_today()


@router.get("/today/questions", response_model=List[Dict[str, Any]])
def get_today_questions(review_service: ReviewService = Depends(get_review_service)) -> List[Dict[str, Any]]:
    """Return today's locked questions without revealing answers or explanations."""
    return review_service.get_daily_questions_for_today()


@router.get("/today/progress", response_model=Dict[str, Any])
def get_today_progress(review_service: ReviewService = Depends(get_review_service)) -> Dict[str, Any]:
    """Return today's stage, summary, counts, and per-section progress."""
    return review_service.get_daily_progress_for_today()


@router.get("/today/status", response_model=Dict[str, Any])
def get_today_status(review_service: ReviewService = Depends(get_review_service)) -> Dict[str, Any]:
    """Return daily generation and completion status, including failure details."""
    return review_service.get_daily_stage_status_for_today()


@router.post("/sessions")
def start_session(
    request: StartSessionRequest,
    review_service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    try:
        result = review_service.start_section_review(request.client_id, request.section_id)
        result["questions"] = [
            {key: value for key, value in question.items()
             if key not in {"answer", "explanation"}}
            for question in result["questions"]
        ]
        result.pop("answered_ids", None)
        result.pop("answers", None)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/sessions/{session_id}")
def get_session(
    session_id: int,
    review_service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    try:
        return review_service.get_session_state(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/sessions/{session_id}/answers")
def submit_session_answer(
    session_id: int,
    request: SubmitSessionAnswerRequest,
    review_service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    try:
        result = review_service.submit_session_answer(
            session_id, request.question_id, request.user_answer,
        )
        result.pop("reference_answer", None)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/sessions/{session_id}/complete")
def complete_session(
    session_id: int,
    request: CompleteSessionRequest,
    review_service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    try:
        state = review_service.get_session_state(session_id)
        session = state["session"]
        section = review_service.note_repo.fetch_section(session["section_id"])
        if section is None:
            raise ValueError("Section not found")
        result = review_service.finish_section_review(
            session_id, session["section_id"], section["heading"], state["answers"],
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _refresh_notes_and_review(review_service: ReviewService) -> Dict[str, Any]:
    """Reconcile the vault and prepare today's persisted question draft."""
    obsidian_service = ObsidianService(note_repo=review_service.note_repo)
    indexed = obsidian_service.sync_vault()
    stage = review_service.prepare_daily_stage()
    progress = review_service.get_daily_progress_for_today()
    return {
        "indexed_or_updated_notes": indexed,
        "daily_stage": stage,
        "progress": progress,
    }


@router.post("/refresh", response_model=Dict[str, Any])
def refresh_review(review_service: ReviewService = Depends(get_review_service)) -> Dict[str, Any]:
    """Scan all vault notes, update PostgreSQL, and draft today's questions."""
    return _refresh_notes_and_review(review_service)
