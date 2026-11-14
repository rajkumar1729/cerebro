
"""ReviewService — Manages spaced repetition quizzes, LLM question generation, and score logging."""
from __future__ import annotations

from typing import List, Dict, Any
import threading
import time

from app.repository.note_repository import NoteRepository
from app.logging_config import setup_logging
from app.config import AppSettings
from app.client.llm.ollama_chat import OllamaChatClient
from app.clock import today

logger = setup_logging()

class ReviewService:
    def __init__(self, note_repo: NoteRepository, llm_chat_client: Any | None = None):
        self.note_repo = note_repo
        settings = AppSettings().llm
        if llm_chat_client is not None:
            self.llm_chat_client = llm_chat_client
        elif settings.llm_provider.lower() == "mlx":
            from app.client.llm.mlx_gemma import MLXGemmaClient
            self.llm_chat_client = MLXGemmaClient(
                settings.mlx_llm_model_path,
                max_tokens=settings.mlx_llm_max_tokens,
                temperature=settings.mlx_llm_temperature,
                top_p=settings.mlx_llm_top_p,
            )
        elif settings.gemini_api_key and settings.llm_provider.lower() == "gemini":
            from app.client.llm.gemini_client import GeminiAIClient
            self.llm_chat_client = GeminiAIClient()
        else:
            self.llm_chat_client = OllamaChatClient()
        self._daily_stop = threading.Event()
        self._daily_thread: threading.Thread | None = None

    def start_daily_scheduler(self) -> None:
        if self._daily_thread and self._daily_thread.is_alive():
            return
        self._daily_stop.clear()
        self._daily_thread = threading.Thread(
            target=self._daily_scheduler_loop, name="daily-review-generator", daemon=True,
        )
        self._daily_thread.start()

    def stop_daily_scheduler(self) -> None:
        self._daily_stop.set()
        if self._daily_thread:
            self._daily_thread.join(timeout=5)
        self._daily_thread = None

    def _daily_scheduler_loop(self) -> None:
        prepared_date = None
        while not self._daily_stop.is_set():
            current_date = today()
            if prepared_date != current_date:
                try:
                    self.prepare_daily_stage()
                    prepared_date = current_date
                except Exception:
                    logger.exception("Daily review generation failed for %s", current_date)
            self._daily_stop.wait(timeout=30)

    def get_due_reviews_for_today(self) -> List[Dict[str, Any]]:
        """Fetch all subtopics due for review today directly from NoteRepository."""
        logger.info("Fetching today's scheduled subtopic reviews...")
        self.prepare_daily_stage()
        return self.note_repo.fetch_sections_to_review_for_specific_date(today())

    def prepare_daily_stage(self) -> dict:
        """Generate and lock today's questions before clients consume them."""
        stage = self.note_repo.get_or_create_daily_stage(today())
        if stage["status"] == "ready":
            return stage
        due = self.note_repo.fetch_sections_to_review_for_specific_date(today())
        try:
            for section in due:
                history = self.note_repo.fetch_review_context(section["section_id"])
                weak = "\n".join(
                    str(row.get("llm_feedback") or "") for row in history
                    if row.get("score") is not None and row["score"] < 4 and row.get("llm_feedback")
                )
                prompt = (
                    f"Topic: {section['note_title']} / {section['heading']}\n\n"
                    f"Learning material:\n{section.get('content') or ''}\n\n"
                    f"Prior weak areas:\n{weak or 'None'}"
                )
                generated = self.llm_chat_client.generate_question(prompt)
                questions = [q.model_dump() for q in generated.questions]
                if not questions:
                    raise RuntimeError(f"LLM generated no questions for section {section['section_id']}")
                self.note_repo.lock_daily_stage_questions(
                    stage["stage_id"], section["section_id"], questions,
                )
            self.note_repo.mark_daily_stage_ready(stage["stage_id"], len(due))
        except Exception as exc:
            self.note_repo.mark_daily_stage_failed(stage["stage_id"], str(exc))
            raise
        return self.note_repo.fetch_daily_stage(today()) or stage

    def get_daily_questions_for_today(self) -> list[dict]:
        self.prepare_daily_stage()
        safe_questions = []
        for row in self.note_repo.fetch_daily_stage_questions_for_date(today()):
            payload = dict(row["payload"])
            payload.pop("answer", None)
            payload.pop("explanation", None)
            safe_questions.append({**row, "payload": payload})
        return safe_questions

    def submit_review_result(
        self,
        section_id: int,
        score: int,
        user_answer: str | None = None,
        llm_feedback: str | None = None,
        satisfied: bool | None = None,
    ) -> None:
        """
        Logs review history and advances subtopic mastery stage to its next schedule.
        """
        logger.info(f"Submitting review result for section_id {section_id} (Score: {score})")
        self.note_repo.update_section_after_review(
            section_id=section_id,
            score=score,
            user_answer=user_answer,
            llm_feedback=llm_feedback,
            satisfied=satisfied,
        )

    def start_section_review(self, telegram_user_id: int, section_id: int) -> dict:
        stage = self.prepare_daily_stage()
        section = self.note_repo.fetch_section(section_id)
        if section is None:
            raise ValueError(f"Section {section_id} not found")
        questions = self.note_repo.fetch_daily_stage_questions(stage["stage_id"], section_id)
        if not questions:
            raise ValueError(f"Section {section_id} is not part of today's review stage")
        active = self.note_repo.fetch_active_session(telegram_user_id, section_id)
        session_id = (
            int(active["session_id"]) if active else self.note_repo.create_session(
                telegram_user_id, section_id, daily_stage_id=stage["stage_id"],
            )
        )
        saved_answers = self.note_repo.fetch_session_answers(session_id)
        answered_ids = {row.get("daily_question_id") for row in saved_answers}
        return {
            "session_id": session_id, "daily_stage_id": stage["stage_id"],
            "section": section, "questions": questions, "answers": saved_answers,
            "answered_ids": answered_ids,
        }

    def evaluate_text_answer(self, question: str, reference_answer: str, user_answer: str) -> dict:
        return self.llm_chat_client.evaluate_answer(question, reference_answer, user_answer).model_dump()

    def evaluate_audio_answer(self, question: str, reference_answer: str, audio: bytes, mime_type: str = "audio/ogg") -> dict:
        method = getattr(self.llm_chat_client, "evaluate_audio_answer", None)
        if method is None and AppSettings().llm.gemini_api_key:
            from app.client.llm.gemini_client import GeminiAIClient
            method = GeminiAIClient().evaluate_audio_answer
        if method is None:
            raise RuntimeError("Voice evaluation requires an audio-capable provider such as MLX Gemma or Gemini")
        return method(question, reference_answer, audio, mime_type).model_dump()

    def get_session_state(self, session_id: int) -> dict:
        session = self.note_repo.fetch_session(session_id)
        if session is None:
            raise ValueError(f"Review session {session_id} not found")
        questions = self.note_repo.fetch_daily_stage_questions(
            session["daily_stage_id"], session["section_id"],
        ) if session.get("daily_stage_id") else []
        answers = self.note_repo.fetch_session_answers(session_id)
        answered_ids = {row.get("daily_question_id") for row in answers}
        safe_questions = []
        for question in questions:
            safe = dict(question)
            safe.pop("answer", None)
            safe.pop("explanation", None)
            safe_questions.append(safe)
        safe_answers = [
            {key: value for key, value in answer.items() if key != "reference_answer"}
            for answer in answers
        ]
        return {
            "session": session,
            "questions": safe_questions,
            "answers": safe_answers,
            "next_question_id": next(
                (q["question_id"] for q in questions if q["question_id"] not in answered_ids),
                None,
            ),
        }

    def submit_session_answer(
        self, session_id: int, question_id: int, user_answer: str | list[str]
    ) -> dict:
        session = self.note_repo.fetch_session(session_id)
        question = self.note_repo.fetch_daily_question(question_id)
        if session is None or question is None:
            raise ValueError("Session or question not found")
        if question["section_id"] != session["section_id"] or question["stage_id"] != session.get("daily_stage_id"):
            raise ValueError("Question does not belong to this review session")

        expected = question.get("answer", [])
        submitted = user_answer if isinstance(user_answer, list) else str(user_answer)
        if question["type"] == "mcq":
            satisfied = submitted == expected
        elif question["type"] == "msq":
            received = set(submitted if isinstance(submitted, list) else [submitted])
            satisfied = received == set(expected)
        else:
            result = self.evaluate_text_answer(
                question["question"], self._reference(question), str(submitted),
            )
            answer = self.record_answer(session_id, question, str(submitted), result)
            return {**answer, "correct": bool(result["satisfied"]),
                    "explanation": question.get("explanation", "")}

        result = {
            "satisfied": satisfied,
            "score": 5 if satisfied else 1,
            "feedback": "Correct." if satisfied else "Incorrect.",
        }
        answer = self.record_answer(session_id, question, str(submitted), result)
        return {**answer, "correct": satisfied, "explanation": question.get("explanation", "")}

    def record_answer(self, session_id: int, question: dict, user_answer: str, result: dict) -> dict:
        stored_answer = result.get("transcription") or user_answer
        answer = {
            "question_id": None, "daily_question_id": question.get("question_id"),
            "question": question["question"],
            "user_answer": stored_answer, "reference_answer": self._reference(question),
            "satisfied": bool(result["satisfied"]), "feedback": result.get("feedback", ""),
        }
        self.note_repo.add_session_answer(session_id, answer)
        return answer

    @staticmethod
    def _reference(question: dict) -> str:
        answer = question.get("answer", "")
        return "; ".join(answer) if isinstance(answer, list) else str(answer)

    def finish_section_review(self, session_id: int, section_id: int, section_title: str, answers: list[dict]) -> dict:
        if not answers:
            raise ValueError("A review session must contain at least one answer")
        score = round(5 * sum(bool(a["satisfied"]) for a in answers) / len(answers))
        satisfied = all(bool(a["satisfied"]) for a in answers)
        if not satisfied:
            score = min(score, 2)
        try:
            overview = self.llm_chat_client.summarize_session(section_title, answers)
        except Exception:
            logger.exception("LLM session overview failed; using persisted evaluation feedback")
            weak = [a.get("feedback", "") for a in answers if not a.get("satisfied")]
            overview = ("Strengths: completed the review session. Weak areas: " +
                        ("; ".join(weak) if weak else "none identified") +
                        ". Revisit weak answers and key concepts in the source section.")
        self.note_repo.complete_review_session(
            session_id, section_id, satisfied=satisfied, score=score, overview=overview,
            user_answer="\n".join(a.get("user_answer", "") for a in answers),
        )
        stage_id = self.note_repo.fetch_daily_stage(today())
        if stage_id and stage_id.get("status") != "completed":
            answers_for_day = self.note_repo.fetch_daily_stage_answers(stage_id["stage_id"])
            completed_sections = {
                row["section_id"] for row in self.note_repo.db.fetch_all(
                    """SELECT section_id FROM review_sessions
                    WHERE daily_stage_id=%s AND completed_at IS NOT NULL""",
                    (stage_id["stage_id"],),
                )
            }
            if stage_id.get("total_sections", 0) > 0 and len(completed_sections) >= stage_id["total_sections"]:
                try:
                    final_summary = self.llm_chat_client.summarize_session(
                        "Daily spaced-repetition review", answers_for_day,
                    )
                except Exception:
                    logger.exception("Daily final validation failed; using answer feedback")
                    final_summary = "Daily review completed. " + "; ".join(
                        row.get("feedback") or "" for row in answers_for_day if row.get("feedback")
                    )
                final_score = round(
                    5 * sum(bool(row.get("satisfied")) for row in answers_for_day)
                    / max(1, len(answers_for_day))
                )
                self.note_repo.mark_daily_stage_completed(
                    stage_id["stage_id"], final_score, final_summary,
                )
        return {"satisfied": satisfied, "score": score, "overview": overview}
