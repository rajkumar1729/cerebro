"""FastAPI router for Review APIs (Today's reviews, review submission, refresh)."""
from __future__ import annotations

from typing import List, Dict, Any, Optional, Iterator
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.service.review_service import ReviewService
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


class ReviewSubmitRequest(BaseModel):
    section_id: int = Field(..., description="ID of the subtopic section reviewed")
    score: int = Field(..., ge=1, le=5, description="Self-assessed review score (1 to 5)")
    user_answer: Optional[str] = Field(None, description="User's answer to the review question")
    llm_feedback: Optional[str] = Field(None, description="LLM feedback or evaluation")


class ReviewSubmitResponse(BaseModel):
    status: str
    message: str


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


@router.post("/submit", response_model=ReviewSubmitResponse)
def submit_review(
    request: ReviewSubmitRequest,
    review_service: ReviewService = Depends(get_review_service)
) -> ReviewSubmitResponse:
    """
    Submit user's review result, log history, and advance the subtopic mastery stage.
    """
    try:
        review_service.submit_review_result(
            section_id=request.section_id,
            score=request.score,
            user_answer=request.user_answer,
            llm_feedback=request.llm_feedback
        )
        return ReviewSubmitResponse(
            status="success",
            message=f"Review result for section_id {request.section_id} recorded successfully."
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@router.get("/refresh", response_model=List[Dict[str, Any]])
def refresh_review(review_service: ReviewService = Depends(get_review_service)) -> List[Dict[str, Any]]:
    """
    Refresh and re-fetch today's review schedule.
    """
    return review_service.get_due_reviews_for_today()
