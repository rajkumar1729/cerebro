"""Telegram interface for persisted, LLM-evaluated Obsidian review sessions."""
from __future__ import annotations

import asyncio
import datetime
import os
import re
from zoneinfo import ZoneInfo
from typing import Any

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
    ContextTypes, MessageHandler, filters,
)

from app.client.db.pg_client import PostgreSQLClient
from app.config import telegram_config
from app.logging_config import setup_logging
from app.repository.note_repository import NoteRepository
from app.service.obsidian_service import ObsidianService
from app.service.review_service import ReviewService

logger = setup_logging()
TIMEZONE = ZoneInfo(os.getenv("APP_TIMEZONE", "Asia/Kolkata"))


class TelegramClient:
    """Runs a polling bot; Telegram sessions are persisted with PostgreSQL."""

    def __init__(self, review_service: ReviewService | None = None):
        self.config = telegram_config()
        if not self.config.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required")
        self.db = None
        if review_service is None:
            self.db = PostgreSQLClient()
            self.review_service = ReviewService(NoteRepository(self.db))
        else:
            self.review_service = review_service
        self.sessions: dict[int, dict[str, Any]] = {}
        self._refresh_lock = asyncio.Lock()
        self.app: Application = ApplicationBuilder().token(self.config.telegram_bot_token).post_init(self._post_init).build()
        self._register_handlers()
        self._register_jobs()

    def _register_handlers(self) -> None:
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("topics", self.topics))
        self.app.add_handler(CommandHandler("refresh", self.refresh))
        self.app.add_handler(CommandHandler("help", self.help_command))
        self.app.add_handler(CallbackQueryHandler(self.handle_topic, pattern=r"^topic_\d+$"))
        self.app.add_handler(CallbackQueryHandler(self.handle_pick, pattern=r"^pick_\d+$"))
        self.app.add_handler(CallbackQueryHandler(self.handle_submit, pattern=r"^submit$"))
        self.app.add_handler(CallbackQueryHandler(self.handle_answer_mode, pattern=r"^mode_(text|voice)$"))
        self.app.add_handler(CallbackQueryHandler(self.handle_next, pattern=r"^next$"))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text))
        self.app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self.handle_voice))

    def _register_jobs(self) -> None:
        if self.app.job_queue is None:
            logger.warning("Telegram JobQueue is unavailable; install python-telegram-bot[job-queue]")
            return
        try:
            hour, minute = map(int, self.config.reminder_time.split(":"))
            reminder_time = datetime.time(hour=hour, minute=minute, tzinfo=TIMEZONE)
        except ValueError:
            reminder_time = datetime.time(hour=9, minute=0, tzinfo=TIMEZONE)
        self.app.job_queue.run_daily(self._morning_task, time=reminder_time, name="daily_due_review")
        self.app.job_queue.run_daily(
            self._daily_generation_task,
            time=datetime.time(hour=0, minute=0, tzinfo=TIMEZONE),
            name="daily_question_generation",
        )

    async def _daily_generation_task(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await asyncio.to_thread(self.review_service.prepare_daily_stage)
        except Exception:
            logger.exception("Midnight daily review generation failed")

    async def _post_init(self, application: Application) -> None:
        await application.bot.set_my_commands([
            BotCommand("start", "Start Cerebro"),
            BotCommand("topics", "Review due sections"),
            BotCommand("refresh", "Sync notes and draft questions"),
            BotCommand("help", "How reviews work"),
        ])

    def _authorized(self, update: Update) -> bool:
        user = update.effective_user
        if not user:
            return False
        allowed = self.config.allowed_user_id_list
        return not allowed or user.id in allowed

    async def _morning_task(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        due = await asyncio.to_thread(self.review_service.get_due_reviews_for_today)
        if not due:
            return
        users = await asyncio.to_thread(self.review_service.note_repo.fetch_telegram_users)
        allowed = self.config.allowed_user_id_list
        if allowed:
            users = [row for row in users if row["telegram_user_id"] in allowed]
        for user in users:
            try:
                await context.bot.send_message(chat_id=user["chat_id"], text=f"You have {len(due)} section(s) due. Use /topics to review.")
            except Exception:
                logger.exception("Failed to deliver daily reminder to %s", user["telegram_user_id"])

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            await update.effective_message.reply_text("This bot is not enabled for your account.")
            return
        user = update.effective_user
        await asyncio.to_thread(
            self.review_service.note_repo.register_telegram_user,
            user.id, update.effective_chat.id, user.username, user.first_name,
        )
        await update.effective_message.reply_text("Welcome to Cerebro. Use /topics to review sections due today.")
        await self.topics(update, context)

    async def topics(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._authorized(update):
            await update.effective_message.reply_text("This bot is not enabled for your account.")
            return
        progress = await asyncio.to_thread(self.review_service.get_daily_progress_for_today)
        if progress["stage"] and progress["stage"].get("status") == "failed":
            await update.effective_message.reply_text(
                "Today's review generation failed. Please try again later or inspect /review/today/status."
            )
            return
        sections = progress["sections"]
        due = [row for row in sections if not row.get("completed_today")]
        completed = [row for row in sections if row.get("completed_today")]
        if not due and not completed:
            await update.effective_message.reply_text("Nothing is due today. Nice work.")
            return
        complete_count = len(completed)
        if due:
            message = (
                "TODAY'S REVIEW\n"
                f"{complete_count} of {len(sections)} sections complete · {len(due)} remaining"
            )
        else:
            message = "TODAY'S REVIEW\nAll due sections are complete for today."
        keyboard = []
        for row in due:
            label = row["heading"]
            remaining = row.get("remaining_count", 0)
            if remaining:
                label += f" · {remaining} questions left"
            keyboard.append([InlineKeyboardButton(
                self._truncate_button_label(label),
                callback_data=f"topic_{row['section_id']}",
            )])
        if keyboard:
            message += "\n\nChoose a section to begin:"
        await update.effective_message.reply_text(
            message, reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None,
        )

    async def refresh(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Synchronize the complete vault and prepare today's question draft."""
        if not self._authorized(update):
            await update.effective_message.reply_text("This bot is not enabled for your account.")
            return

        if self._refresh_lock.locked():
            await update.effective_message.reply_text("A refresh is already in progress. Please try /topics shortly.")
            return

        await update.effective_message.reply_text(
            "Refreshing your notes and preparing today’s questions…"
        )
        async with self._refresh_lock:
            try:
                indexed = await asyncio.to_thread(self._refresh_notes_and_questions)
            except Exception as exc:
                logger.exception("Telegram refresh failed")
                await update.effective_message.reply_text(
                    f"Refresh failed: {exc}\n\nYour existing notes and review data were not deleted."
                )
                return

        stage = indexed["stage"]
        status = stage.get("status", "unknown") if stage else "unknown"
        total_sections = stage.get("total_sections", 0) if stage else 0
        await update.effective_message.reply_text(
            f"Refresh complete. Indexed/updated {indexed['indexed']} note(s).\n"
            f"Today’s question draft: {total_sections} section(s) ({status}).\n\n"
            "Use /topics to start reviewing."
        )

    def _refresh_notes_and_questions(self) -> dict[str, Any]:
        """Run a full vault reconciliation, then draft today's review questions."""
        vault_service = ObsidianService(note_repo=self.review_service.note_repo)
        indexed = vault_service.sync_vault()
        stage = self.review_service.prepare_daily_stage()
        return {"indexed": indexed, "stage": stage}

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(
            "Commands:\n"
            "/start — register and show due topics\n"
            "/topics — show today’s pending revisions\n"
            "/refresh — scan all notes, update the database, and draft questions\n"
            "/help — show this help\n\n"
            "MCQ/MSQ use buttons. Short answers accept text or voice. "
            "Every answer is evaluated and saved; weak sections return tomorrow."
        )

    async def handle_topic(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        if not self._authorized(update):
            await query.edit_message_text("This bot is not enabled for your account.")
            return
        section_id = int(query.data.removeprefix("topic_"))
        await query.edit_message_text("Preparing targeted questions from your notes…")
        try:
            created = await asyncio.to_thread(self.review_service.start_section_review, update.effective_user.id, section_id)
        except Exception as exc:
            logger.exception("Could not create review session for section %s", section_id)
            await query.edit_message_text(f"Could not prepare this review: {exc}")
            return
        answered_ids = created.get("answered_ids", set())
        next_index = next(
            (index for index, question in enumerate(created["questions"])
             if question.get("question_id") not in answered_ids),
            len(created["questions"]),
        )
        self.sessions[update.effective_user.id] = {
            **created, "index": next_index, "answers": created.get("answers", []),
            "selected": set(), "waiting_for": None,
        }
        await self._render(query, update.effective_user.id, edit=True)

    async def _render(self, target: Any, user_id: int, edit: bool = False) -> None:
        session = self.sessions[user_id]
        idx = session["index"]
        if idx >= len(session["questions"]):
            await self._finish(target, user_id, edit)
            return
        q = session["questions"][idx]
        question_type = q["type"]
        if question_type == "mcq":
            instruction = "Choose one option, then check your answer."
            type_label = "Single choice"
        elif question_type == "msq":
            instruction = "Select all that apply, then check your answer."
            type_label = "Multiple select"
        else:
            instruction = "Answer in your own words."
            type_label = "Short answer"

        body = (
            "TODAY'S REVIEW\n"
            f"{session['section']['heading']}\n"
            f"Question {idx + 1} of {len(session['questions'])} · {type_label}\n\n"
            f"{q['question']}"
        )
        keyboard: list[list[InlineKeyboardButton]] = []
        if question_type in ("mcq", "msq"):
            selected = session["selected"]
            labels = [
                self._option_button_label(n, option, n in selected)
                for n, option in enumerate(q["options"])
            ]
            if any(truncated for _, truncated in labels):
                body += "\n\nOptions:\n" + "\n".join(
                    f"{self._option_label(n)}. {option}"
                    for n, option in enumerate(q["options"])
                )
            selected_labels = ", ".join(
                self._option_label(n) for n in sorted(selected)
            ) or "none"
            body += f"\n\n{instruction}\nSelected: {selected_labels}"

            for n, (label, _) in enumerate(labels):
                keyboard.append([InlineKeyboardButton(label, callback_data=f"pick_{n}")])
            keyboard.append([InlineKeyboardButton(
                f"Check answer · {len(selected)} selected",
                callback_data="submit",
            )])
        else:
            body += f"\n\n{instruction}"
            keyboard.append([
                InlineKeyboardButton("Type an answer", callback_data="mode_text"),
                InlineKeyboardButton("Send a voice answer", callback_data="mode_voice"),
            ])
        markup = InlineKeyboardMarkup(keyboard)
        if edit and hasattr(target, "edit_message_text"):
            await target.edit_message_text(body, reply_markup=markup)
        else:
            message = target.message if hasattr(target, "message") else target
            await message.reply_text(body, reply_markup=markup)

    @staticmethod
    def _option_label(index: int) -> str:
        return chr(ord("A") + index) if index < 26 else f"Option {index + 1}"

    @classmethod
    def _option_button_label(cls, index: int, option: str, selected: bool) -> tuple[str, bool]:
        prefix = f"[x] " if selected else "[ ] "
        label = f"{prefix}{cls._option_label(index)}. {option}"
        if len(label) <= 64:
            return label, False
        return f"{label[:61]}...", True

    @staticmethod
    def _truncate_button_label(label: str) -> str:
        return label if len(label) <= 64 else f"{label[:61]}..."

    @staticmethod
    def _format_markdown_text(text: str) -> str:
        lines = []
        in_code_block = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                in_code_block = not in_code_block
                continue
            if in_code_block:
                lines.append(f"    {line.strip()}")
                continue
            if not stripped:
                lines.append("")
                continue
            if re.fullmatch(r"(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})", stripped):
                lines.append("")
                continue

            heading = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
            if heading:
                line = heading.group(1)
            else:
                bullet = re.match(r"^(\s*)[*+-]\s+(.*)$", line)
                numbered = re.match(r"^(\s*\d+[.)])\s+(.*)$", line)
                if bullet:
                    line = f"{bullet.group(1)}• {bullet.group(2)}"
                elif numbered:
                    line = f"{numbered.group(1)} {numbered.group(2)}"
                else:
                    line = re.sub(r"^\s{0,3}>\s?", "│ ", line)

            line = re.sub(r"`([^`\n]+)`", r"\1", line)
            line = re.sub(
                r"\*\*(.+?)\*\*|__(.+?)__",
                lambda match: match.group(1) or match.group(2),
                line,
            )
            line = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", line)
            line = re.sub(r"(?<![\w])_([^_\n]+)_(?![\w])", r"\1", line)
            line = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", line)
            lines.append(line.rstrip())

        formatted = []
        for line in lines:
            if not line and (not formatted or not formatted[-1]):
                continue
            formatted.append(line)
        return "\n".join(formatted).strip()

    async def handle_pick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        session = self.sessions.get(update.effective_user.id)
        if not session:
            await query.edit_message_text("Session expired. Use /topics.")
            return
        idx = int(query.data.removeprefix("pick_"))
        q = session["questions"][session["index"]]
        if idx < 0 or idx >= len(q["options"]):
            return
        if q["type"] == "mcq":
            session["selected"] = {idx}
        else:
            selected = session["selected"]
            selected.symmetric_difference_update({idx})
        await self._render(query, update.effective_user.id, edit=True)

    async def handle_submit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        session = self.sessions.get(update.effective_user.id)
        if not session:
            await query.answer("Session expired. Use /topics.")
            await query.edit_message_text("Session expired. Use /topics.")
            return
        q = session["questions"][session["index"]]
        selected = session["selected"]
        if not selected:
            await query.answer("Select at least one option first.", show_alert=True)
            return
        await query.answer()
        selected_text = [q["options"][i] for i in sorted(selected)]
        expected = q["answer"] if isinstance(q["answer"], list) else [q["answer"]]
        correct = set(selected_text) == set(expected)
        result = {"satisfied": correct, "score": 5 if correct else 1,
                  "feedback": "Correct." if correct else f"Reference answer: {', '.join(expected)}"}
        user_answer = ", ".join(selected_text)
        await self._accept_answer(query, session, q, user_answer, result)

    async def handle_answer_mode(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        session = self.sessions.get(update.effective_user.id)
        if not session:
            await query.edit_message_text("Session expired. Use /topics.")
            return
        session["waiting_for"] = query.data.removeprefix("mode_")
        await query.edit_message_text("Send your short answer as a text message." if session["waiting_for"] == "text" else "Record and send your voice answer.")

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        session = self.sessions.get(update.effective_user.id)
        if not session or session.get("waiting_for") != "text":
            return
        q = session["questions"][session["index"]]
        text = update.effective_message.text or ""
        await update.effective_message.reply_text("Evaluating your answer…")
        try:
            result = await asyncio.to_thread(self.review_service.evaluate_text_answer, q["question"], str(q["answer"]), text)
        except Exception as exc:
            logger.exception("Text answer evaluation failed")
            await update.effective_message.reply_text(f"Evaluation failed; please try again. {exc}")
            return
        await self._accept_answer(update.effective_message, session, q, text, result)

    async def handle_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        session = self.sessions.get(update.effective_user.id)
        if not session or session.get("waiting_for") != "voice":
            return
        q = session["questions"][session["index"]]
        media = update.effective_message.voice or update.effective_message.audio
        await update.effective_message.reply_text("Evaluating your voice answer…")
        try:
            tg_file = await context.bot.get_file(media.file_id)
            audio = bytes(await tg_file.download_as_bytearray())
            mime_type = "audio/ogg" if update.effective_message.voice else (media.mime_type or "audio/ogg")
            result = await asyncio.to_thread(self.review_service.evaluate_audio_answer, q["question"], str(q["answer"]), audio, mime_type)
        except Exception as exc:
            logger.exception("Voice answer evaluation failed")
            await update.effective_message.reply_text(f"Voice evaluation failed; please try again. {exc}")
            return
        await self._accept_answer(update.effective_message, session, q, "[voice response]", result)

    async def _accept_answer(self, target: Any, session: dict, question: dict, user_answer: str, result: dict) -> None:
        try:
            answer = await asyncio.to_thread(self.review_service.record_answer, session["session_id"], question, user_answer, result)
        except Exception as exc:
            logger.exception("Could not persist review answer")
            await target.reply_text(f"Could not save your answer; please retry. {exc}")
            return
        session["answers"].append(answer)
        session["waiting_for"] = None
        session["selected"] = set()
        message = target.message if hasattr(target, "message") else target
        outcome = "Good answer" if result["satisfied"] else "Keep practicing"
        feedback = self._format_markdown_text(result.get("feedback", ""))
        await message.reply_text(
            f"{outcome}\n{feedback}\n\nContinue when ready.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Next question", callback_data="next")
            ]]),
        )

    async def handle_next(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        user_id = update.effective_user.id
        session = self.sessions.get(user_id)
        if not session:
            await query.edit_message_text("Session expired. Use /topics.")
            return
        session["index"] += 1
        await self._render(query, user_id, edit=True)

    async def _finish(self, target: Any, user_id: int, edit: bool) -> None:
        session = self.sessions[user_id]
        try:
            result = await asyncio.to_thread(
                self.review_service.finish_section_review, session["session_id"],
                session["section"]["section_id"], session["section"]["heading"], session["answers"],
            )
        except Exception as exc:
            logger.exception("Could not finish review session")
            message = f"Session answers are saved, but final scheduling failed: {exc}"
        else:
            schedule = "advanced to the next interval" if result["satisfied"] else "scheduled for tomorrow"
            overview = self._format_markdown_text(result["overview"])
            message = f"Review complete · {schedule}\n\n{overview}"
        self.sessions.pop(user_id, None)
        if edit and hasattr(target, "edit_message_text"):
            await target.edit_message_text(message)
        else:
            msg = target.message if hasattr(target, "message") else target
            await msg.reply_text(message)

    def run(self) -> None:
        logger.info("Telegram bot polling started")
        self.app.run_polling(drop_pending_updates=True)


def main() -> None:
    TelegramClient().run()


if __name__ == "__main__":
    main()
