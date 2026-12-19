
"""ReviewService — Manages spaced repetition quizzes, LLM question generation, and score logging."""
from __future__ import annotations

from typing import List, Dict, Any
from datetime import datetime, timedelta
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
            logger.info("LLM client injected: %s", type(llm_chat_client).__name__)
        elif settings.llm_provider.lower() == "mlx":
            from app.client.llm.mlx_gemma import MLXGemmaClient
            logger.info(
                "Selecting MLX provider | model_path=%s | max_tokens=%s | temperature=%s | top_p=%s",
                settings.mlx_llm_model_path, settings.mlx_llm_max_tokens,
                settings.mlx_llm_temperature, settings.mlx_llm_top_p,
            )
            self.llm_chat_client = MLXGemmaClient(
                settings.mlx_llm_model_path,
                max_tokens=settings.mlx_llm_max_tokens,
                temperature=settings.mlx_llm_temperature,
                top_p=settings.mlx_llm_top_p,
            )
        elif settings.gemini_api_key and settings.llm_provider.lower() == "gemini":
            from app.client.llm.gemini_client import GeminiAIClient
            logger.info("Selecting Gemini provider | model=%s | api_key_configured=true", settings.gemini_chat_model)
            self.llm_chat_client = GeminiAIClient()
        elif settings.llm_provider.lower() == "gemini":
            raise RuntimeError(
                "LLM_PROVIDER=gemini but GEMINI_API_KEY is empty. "
                "Set GEMINI_API_KEY and restart the service."
            )
        else:
            if settings.llm_provider.lower() not in {"ollama", ""}:
                raise RuntimeError(f"Unsupported LLM_PROVIDER={settings.llm_provider!r}")
            logger.info("Selecting Ollama provider | model=%s | base_url=%s", settings.ollama_chat_model, settings.ollama_base_url)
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
                    self.cleanup_old_daily_stages()
                    prepared_date = current_date
                except Exception:
                    logger.exception("Daily review generation failed for %s", current_date)
            self._daily_stop.wait(timeout=30)

    def get_due_reviews_for_today(self) -> List[Dict[str, Any]]:
        """Return the sections captured by today's locked review stage."""
        logger.info("Fetching today's scheduled subtopic reviews...")
        self.prepare_daily_stage()
        return self.note_repo.fetch_daily_stage_sections(today())

    def prepare_daily_stage(self) -> dict:
        """Generate and lock today's questions before clients consume them."""
        stage, claimed = self.note_repo.claim_daily_stage_generation(today())
        if not claimed and stage["status"] not in {"ready", "in_progress"}:
            return stage
        due = self.note_repo.fetch_sections_to_review_for_specific_date(today())
        try:
            newly_added = 0
            for section in due:
                existing = self.note_repo.fetch_daily_stage_questions(
                    stage["stage_id"], section["section_id"],
                )
                if existing:
                    continue
                history = self.note_repo.fetch_review_context(section["section_id"])
                weak = "\n".join(
                    str(row.get("llm_feedback") or "") for row in history
                    if row.get("score") is not None and row["score"] < 4 and row.get("llm_feedback")
                )
                prompt = (
                    f"Section heading: {section['heading']}\n\n"
                    f"Section context:\n{section.get('content') or ''}\n\n"
                    f"Prior weak areas:\n{weak or 'None'}"
                )
                provider = type(self.llm_chat_client).__name__
                started = time.monotonic()
                logger.info(
                    "Generating questions | provider=%s | stage_id=%s | section_id=%s | prompt_chars=%s",
                    provider, stage["stage_id"], section["section_id"], len(prompt),
                )
                try:
                    generated = self.llm_chat_client.generate_question(prompt)
                    questions = [q.model_dump() for q in generated.questions]
                    self._validate_generated_questions(questions, section["section_id"])
                    self.note_repo.lock_daily_stage_questions(
                        stage["stage_id"], section["section_id"], questions,
                    )
                except Exception:
                    logger.exception(
                        "Question generation failed | provider=%s | stage_id=%s | section_id=%s | elapsed_ms=%s",
                        provider, stage["stage_id"], section["section_id"],
                        int((time.monotonic() - started) * 1000),
                    )
                    raise
                logger.info(
                    "Questions generated | provider=%s | stage_id=%s | section_id=%s | count=%s | elapsed_ms=%s",
                    provider, stage["stage_id"], section["section_id"], len(questions),
                    int((time.monotonic() - started) * 1000),
                )
                newly_added += 1
            if claimed:
                self.note_repo.mark_daily_stage_ready(stage["stage_id"], len(due))
            elif newly_added > 0:
                self.note_repo.db.update(
                    "daily_review_stages",
                    {"total_sections": len(due), "updated_at": datetime.now()},
                    "stage_id=%s", (stage["stage_id"],),
                )
        except Exception as exc:
            if claimed:
                self.note_repo.mark_daily_stage_failed(stage["stage_id"], str(exc))
            raise
        return self.note_repo.fetch_daily_stage(today()) or stage

    @staticmethod
    def _validate_generated_questions(questions: list[dict], section_id: int) -> None:
        if not questions:
            raise ValueError(f"LLM generated no questions for section {section_id}")
        allowed_types = {"mcq", "msq", "seq"}
        for index, question in enumerate(questions):
            question_type = question.get("type")
            if question_type not in allowed_types:
                raise ValueError(f"Invalid question type at position {index}")
            if not str(question.get("question") or "").strip():
                raise ValueError(f"Question {index} has no prompt")
            if not str(question.get("explanation") or "").strip():
                raise ValueError(f"Question {index} has no explanation")
            options = question.get("options") or []
            if question_type in {"mcq", "msq"}:
                if len(options) < 2 or len(set(options)) != len(options):
                    raise ValueError(f"Question {index} has invalid options")
                answer = question.get("answer")
                answers = [answer] if question_type == "mcq" else answer
                if question_type == "mcq" and answer not in options:
                    raise ValueError(f"MCQ {index} answer is not an option")
                if question_type == "msq" and (
                    not isinstance(answers, list) or not answers
                    or not set(answers).issubset(set(options))
                ):
                    raise ValueError(f"MSQ {index} answers are invalid")
            elif options:
                raise ValueError(f"Sentence question {index} must have empty options")

    def cleanup_old_daily_stages(self) -> int:
        retention = AppSettings().cerebro.review_stage_retention_days
        return self.note_repo.cleanup_daily_stages(
            today() - timedelta(days=retention)
        )

    def get_daily_questions_for_today(self) -> list[dict]:
        self.prepare_daily_stage()
        safe_questions = []
        for row in self.note_repo.fetch_daily_stage_questions_for_date(today()):
            payload = dict(row["payload"])
            payload.pop("answer", None)
            payload.pop("explanation", None)
            safe_questions.append({**row, "payload": payload})
        return safe_questions

    def get_daily_progress_for_today(self) -> dict:
        self.prepare_daily_stage()
        stage = self.note_repo.fetch_daily_stage(today())
        sections = self.note_repo.fetch_daily_stage_progress(today())
        answers = self.note_repo.fetch_daily_stage_answers(stage["stage_id"]) if stage else []
        answered_by_section: dict[int, set[int]] = {}
        for answer in answers:
            answered_by_section.setdefault(answer["section_id"], set()).add(
                answer["daily_question_id"]
            )
        for section in sections:
            questions = self.note_repo.fetch_daily_stage_questions(
                stage["stage_id"], section["section_id"],
            ) if stage else []
            answered_count = len(answered_by_section.get(section["section_id"], set()))
            section["question_count"] = len(questions)
            section["answered_count"] = answered_count
            section["remaining_count"] = max(0, len(questions) - answered_count)
        completed = [row for row in sections if row.get("completed_today")]
        pending = [row for row in sections if not row.get("completed_today")]
        return {
            "stage": stage,
            "sections": sections,
            "completed_sections": len(completed),
            "pending_sections": len(pending),
            "summary": stage.get("final_summary") if stage else None,
            "score": stage.get("final_score") if stage else None,
        }

    def get_daily_stage_status_for_today(self) -> dict:
        stage = self.note_repo.fetch_daily_stage(today())
        if stage is None:
            stage = self.prepare_daily_stage()
        progress = self.get_daily_progress_for_today() if stage.get("status") != "failed" else None
        return {
            "stage": stage,
            "progress": progress,
            "last_error": stage.get("last_error"),
            "generation_attempts": stage.get("generation_attempts", 0),
        }

    def start_section_review(self, telegram_user_id: int, section_id: int) -> dict:
        stage = self.prepare_daily_stage()
        section = self.note_repo.fetch_section(section_id)
        if section is None:
            raise ValueError(f"Section {section_id} not found")
        active_today = {
            row["section_id"] for row in self.note_repo.fetch_daily_stage_sections(today())
        }
        if section_id not in active_today:
            raise ValueError(f"Section {section_id} is already completed or not active in today's review")
        questions = self.note_repo.fetch_daily_stage_questions(stage["stage_id"], section_id)
        if not questions:
            raise ValueError(f"Section {section_id} is not part of today's review stage")
        active = self.note_repo.fetch_active_session(telegram_user_id, section_id)
        session_id = (
            int(active["session_id"]) if active else self.note_repo.create_session(
                telegram_user_id, section_id, daily_stage_id=stage["stage_id"],
            )
        )
        self.note_repo.mark_daily_stage_in_progress(stage["stage_id"])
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
        session_state = self.get_session_state(session_id)
        session = session_state["session"]
        if int(session["section_id"]) != int(section_id):
            raise ValueError("Section does not belong to this review session")
        if session.get("completed_at") is not None:
            raise ValueError("Review session is already completed")
        required_ids = {
            question["question_id"] for question in session_state["questions"]
        }
        answered_ids = {
            answer.get("daily_question_id") for answer in session_state["answers"]
        }
        missing_ids = required_ids - answered_ids
        if missing_ids:
            raise ValueError(
                f"Cannot complete review session; {len(missing_ids)} question(s) remain unanswered"
            )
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
            try:
                progress_summary = self.llm_chat_client.summarize_session(
                    "Completed topics from today's spaced-repetition review", answers_for_day,
                )
                progress_score = round(
                    5 * sum(bool(row.get("satisfied")) for row in answers_for_day)
                    / max(1, len(answers_for_day))
                )
                self.note_repo.update_daily_stage_summary(
                    stage_id["stage_id"], progress_score, progress_summary,
                )
            except Exception:
                logger.exception("Could not refresh partial daily review summary")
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
