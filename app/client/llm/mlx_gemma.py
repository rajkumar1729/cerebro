"""Local MLX Gemma 4 client with the same interface as Ollama/Gemini clients."""

from __future__ import annotations

import json
import mimetypes
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from pydantic import BaseModel

from app.client.llm.ollama_chat import AnswerEvaluation, GENERATE_QUESTION_PROMPT
from app.model.question import QuestionList
from app.logging_config import get_logger

logger = get_logger(__name__)


class ValidateAnswerResponse(BaseModel):
    correct: bool
    reasoning: str


class MLXGemmaClient:
    """Run local Gemma 4 MLX inference for questions, evaluation, and audio."""

    def __init__(
        self,
        model_path: str,
        *,
        max_tokens: int = 768,
        temperature: float = 0.2,
        top_p: float = 0.95,
    ):
        if not model_path or not model_path.strip():
            raise ValueError("MLX Gemma model path is required")
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        if not 0.0 <= temperature:
            raise ValueError("temperature must be non-negative")
        if not 0.0 < top_p <= 1.0:
            raise ValueError("top_p must be in the range (0, 1]")

        self.model = model_path
        self.model_path = Path(model_path).expanduser()
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.top_p = top_p
        self._model: Any | None = None
        self._processor: Any | None = None
        self._config: Any | None = None
        self._load_lock = threading.Lock()
        self._generation_lock = threading.Lock()

    def _load(self) -> tuple[Any, Any, Any]:
        if self._model is not None and self._processor is not None:
            return self._model, self._processor, self._config

        with self._load_lock:
            if self._model is not None and self._processor is not None:
                return self._model, self._processor, self._config
            if not self.model_path.exists():
                logger.error("MLX Gemma model path does not exist: %s", self.model_path)
                raise FileNotFoundError(f"MLX Gemma model not found: {self.model_path}")
            try:
                from mlx_vlm import load
                from mlx_vlm.utils import load_config
            except ImportError as exc:
                raise RuntimeError(
                    "MLX Gemma is unavailable. Install mlx-vlm on Apple Silicon."
                ) from exc

            logger.info("Loading MLX Gemma model from %s", self.model_path)
            try:
                self._model, self._processor = load(str(self.model_path))
                self._config = load_config(str(self.model_path))
            except Exception:
                logger.exception("MLX Gemma model load failed | model_path=%s", self.model_path)
                raise
            return self._model, self._processor, self._config

    def _format_messages(self, messages: list[dict[str, str]]) -> str:
        _, processor, config = self._load()
        try:
            from mlx_vlm.prompt_utils import apply_chat_template
        except ImportError as exc:
            raise RuntimeError("mlx-vlm prompt utilities are unavailable") from exc

        return apply_chat_template(
            processor,
            config,
            messages,
            add_generation_prompt=True,
            num_images=0,
            num_audios=0,
            enable_thinking=False,
        )

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Generate a text response from the local Gemma model."""
        model, processor, _ = self._load()
        try:
            from mlx_vlm import generate
        except ImportError as exc:
            raise RuntimeError("mlx-vlm is unavailable") from exc

        prompt = self._format_messages(messages)
        with self._generation_lock:
            result = generate(
                model=model,
                processor=processor,
                prompt=prompt,
                max_tokens=max_tokens or self.max_tokens,
                temperature=self.temperature if temperature is None else temperature,
                top_p=self.top_p,
            )
        if not isinstance(result, str):
            result = getattr(result, "text", result)
        if not isinstance(result, str):
            raise RuntimeError(f"Unexpected MLX Gemma response: {result!r}")
        return result.strip()

    def generate_question(self, contents: str) -> QuestionList:
        logger.info("MLX question request started | model_path=%s | prompt_chars=%s", self.model_path, len(contents))
        try:
            response = self.chat([
                {"role": "system", "content": GENERATE_QUESTION_PROMPT},
                {"role": "user", "content": contents},
            ], temperature=0.2)
            cleaned = self._strip_json_fences(response)
            result = QuestionList.model_validate_json(cleaned)
            logger.info("MLX question request succeeded | question_count=%s | response_chars=%s", len(result.questions), len(response))
            return result
        except Exception:
            logger.exception("MLX question request failed | model_path=%s | prompt_chars=%s", self.model_path, len(contents))
            raise

    def evaluate_answer(self, question: str, reference_answer: str, user_answer: str) -> AnswerEvaluation:
        prompt = (
            "Evaluate the learner's answer for conceptual correctness, completeness, and relevance. "
            "Accept valid paraphrases. A response is satisfied only when it demonstrates the essential "
            "ideas in the reference. Return JSON with satisfied (boolean), score (1-5), strengths "
            "(array), weaknesses (array), and feedback (string).\n\n"
            f"Question: {question}\nReference answer: {reference_answer}\nLearner answer: {user_answer}"
        )
        response = self.chat([{"role": "user", "content": prompt}], temperature=0.1)
        result = AnswerEvaluation.model_validate_json(self._strip_json_fences(response))
        result.score = max(1, min(5, result.score))
        return result

    def summarize_session(self, topic: str, answers: list[dict]) -> str:
        prompt = (
            "Summarize this active-recall session. State strengths, weak concepts, and one actionable "
            "practice suggestion. Be concise and base conclusions only on this data.\n"
            f"Topic: {topic}\nSession data: {json.dumps(answers, ensure_ascii=False)}"
        )
        return self.chat([{"role": "user", "content": prompt}], temperature=0.3, max_tokens=400)

    def evaluate_audio_answer(
        self,
        question: str,
        reference_answer: str,
        audio: bytes,
        mime_type: str = "audio/ogg",
    ) -> AnswerEvaluation:
        """Transcribe and evaluate audio using Gemma 4's local audio input."""
        model, processor, config = self._load()
        try:
            from mlx_vlm import generate
            from mlx_vlm.prompt_utils import apply_chat_template
        except ImportError as exc:
            raise RuntimeError("mlx-vlm is unavailable") from exc

        suffix = mimetypes.guess_extension(mime_type) or ".audio"
        if suffix == ".oga":
            suffix = ".ogg"
        prompt_messages = [{
            "role": "user",
            "content": (
                "Listen to the learner's spoken answer, transcribe it, and evaluate conceptual "
                "correctness, completeness, and relevance. Accept valid paraphrases; do not require "
                "verbatim wording. Return JSON with satisfied, score from 1 to 5, strengths, "
                "weaknesses, feedback, and transcription.\n\n"
                f"Question: {question}\nReference answer: {reference_answer}"
            ),
        }]

        with NamedTemporaryFile(suffix=suffix, delete=False) as temporary:
            temporary.write(audio)
            audio_path = temporary.name
        try:
            prompt = apply_chat_template(
                processor,
                config,
                prompt_messages,
                add_generation_prompt=True,
                num_images=0,
                num_audios=1,
                enable_thinking=False,
            )
            with self._generation_lock:
                response = generate(
                    model=model,
                    processor=processor,
                    prompt=prompt,
                    audio=[audio_path],
                    max_tokens=self.max_tokens,
                    temperature=0.1,
                    top_p=self.top_p,
                )
            if not isinstance(response, str):
                response = getattr(response, "text", response)
            result = AnswerEvaluation.model_validate_json(self._strip_json_fences(str(response)))
            result.score = max(1, min(5, result.score))
            return result
        finally:
            Path(audio_path).unlink(missing_ok=True)

    def validate_answer_with_audio(self, question: str, audio: bytes, reference_answer: str) -> ValidateAnswerResponse:
        result = self.evaluate_audio_answer(question, reference_answer, audio)
        return ValidateAnswerResponse(correct=result.satisfied, reasoning=result.feedback)

    @staticmethod
    def _strip_json_fences(text: str) -> str:
        cleaned = text.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()
        return cleaned

    def is_available(self) -> bool:
        try:
            import mlx_vlm  # noqa: F401
            return self.model_path.is_dir()
        except ImportError:
            return False
