from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.client.telegram.telegram_bot_client import TelegramClient


class ReplyTarget:
    def __init__(self):
        self.text = ""
        self.reply_markup = None

    async def reply_text(self, text, reply_markup=None):
        self.text = text
        self.reply_markup = reply_markup


def _render(question: dict, selected: set[int] | None = None) -> ReplyTarget:
    client = TelegramClient.__new__(TelegramClient)
    client.sessions = {
        1: {
            "index": 0,
            "questions": [question],
            "section": {"note_title": "Learning Notes", "heading": "Core Ideas"},
            "selected": selected or set(),
        }
    }
    target = ReplyTarget()
    asyncio.run(client._render(target, 1))
    return target


def test_multiple_select_shows_section_context_and_direct_option_buttons():
    target = _render(
        {
            "type": "msq",
            "question": "Which are valid examples?",
            "options": [
                "A detailed option that would be too long for an inline button",
                "Second option",
                "Third option",
            ],
        },
        selected={1},
    )

    assert "TODAY'S REVIEW" in target.text
    assert "Core Ideas" in target.text
    assert "Learning Notes" not in target.text
    assert "Question 1 of 1 · Multiple select" in target.text
    assert "Select all that apply, then check your answer." in target.text
    assert "Selected: B" in target.text
    assert "A. A detailed option that would be too long for an inline button" in target.text
    buttons = target.reply_markup.inline_keyboard
    button_text = [button.text for row in buttons for button in row]
    assert button_text[0].startswith("[ ] A. A detailed option")
    assert len(button_text[0]) == 64
    assert button_text[0].endswith("...")
    assert button_text[1:] == [
        "[x] B. Second option",
        "[ ] C. Third option",
        "Check answer · 1 selected",
    ]
    assert [row[0].callback_data for row in buttons] == [
        "pick_0", "pick_1", "pick_2", "submit",
    ]


def test_short_answer_shows_text_and_voice_choices():
    target = _render({
        "type": "seq",
        "question": "Explain the main idea.",
        "options": [],
    })

    assert "Short answer" in target.text
    assert "Answer in your own words." in target.text
    assert [button.callback_data for button in target.reply_markup.inline_keyboard[0]] == [
        "mode_text",
        "mode_voice",
    ]
    assert [button.text for button in target.reply_markup.inline_keyboard[0]] == [
        "Type an answer",
        "Send a voice answer",
    ]


def test_short_options_are_shown_as_the_inline_choices():
    target = _render({
        "type": "mcq",
        "question": "Which is correct?",
        "options": ["First", "Second"],
    })

    assert "Options:" not in target.text
    assert [row[0].text for row in target.reply_markup.inline_keyboard] == [
        "[ ] A. First",
        "[ ] B. Second",
        "Check answer · 0 selected",
    ]


def test_topic_button_labels_stay_within_telegram_limit():
    label = TelegramClient._truncate_button_label("A" * 70)

    assert len(label) == 64
    assert label.endswith("...")


def test_topics_shows_completion_summary_and_remaining_question_count():
    client = TelegramClient.__new__(TelegramClient)
    client._authorized = lambda update: True
    client.review_service = SimpleNamespace(
        get_daily_progress_for_today=lambda: {
            "stage": None,
            "sections": [
                {
                    "section_id": 7,
                    "note_title": "Learning Notes",
                    "heading": "Core Ideas",
                    "completed_today": False,
                    "remaining_count": 3,
                },
                {
                    "section_id": 8,
                    "note_title": "Learning Notes",
                    "heading": "Definitions",
                    "completed_today": True,
                    "remaining_count": 0,
                },
            ],
        }
    )
    target = ReplyTarget()

    asyncio.run(client.topics(SimpleNamespace(effective_message=target), None))

    assert "1 of 2 sections complete · 1 remaining" in target.text
    assert "Definitions" not in target.text
    assert target.reply_markup.inline_keyboard[0][0].text == (
        "Core Ideas · 3 questions left"
    )
    assert target.reply_markup.inline_keyboard[0][0].callback_data == "topic_7"


def test_topics_hides_completed_topic_names_when_all_sections_are_done():
    client = TelegramClient.__new__(TelegramClient)
    client._authorized = lambda update: True
    client.review_service = SimpleNamespace(
        get_daily_progress_for_today=lambda: {
            "stage": None,
            "sections": [{
                "section_id": 8,
                "note_title": "Learning Notes",
                "heading": "Definitions",
                "completed_today": True,
                "remaining_count": 0,
            }],
        }
    )
    target = ReplyTarget()

    asyncio.run(client.topics(SimpleNamespace(effective_message=target), None))

    assert target.text == "TODAY'S REVIEW\nAll due sections are complete for today."
    assert "Definitions" not in target.text
    assert target.reply_markup is None


def test_markdown_review_summary_is_readable_as_telegram_plain_text():
    markdown = """### **Performance Summary: Section 2 — LangGraph**

* **Strengths:**
  * Recognized that **nodes** represent the units of execution within a graph.
* **Weak Concepts:**
  * **Routing mechanisms:** Confused standard edges with **conditional edges**.
---
### **Actionable Practice Suggestion**
Build a minimal workflow:
1. Use a **shared state schema**.
2. Add `add_conditional_edges` to route to `END`.
"""

    formatted = TelegramClient._format_markdown_text(markdown)

    assert "###" not in formatted
    assert "**" not in formatted
    assert "`" not in formatted
    assert "---" not in formatted
    assert "Performance Summary: Section 2 — LangGraph" in formatted
    assert "• Strengths:" in formatted
    assert "  • Recognized that nodes represent the units of execution within a graph." in formatted
    assert "• Routing mechanisms: Confused standard edges with conditional edges." in formatted
    assert "1. Use a shared state schema." in formatted
    assert "add_conditional_edges" in formatted


def test_finish_sends_cleaned_markdown_overview():
    client = TelegramClient.__new__(TelegramClient)
    client.sessions = {
        1: {
            "session_id": 12,
            "section": {"section_id": 7, "heading": "LangGraph"},
            "answers": [],
        }
    }
    client.review_service = SimpleNamespace(
        finish_section_review=lambda *args: {
            "satisfied": False,
            "overview": "### **Performance Summary**\n* Weak concepts: **routing**.",
        }
    )
    target = ReplyTarget()

    asyncio.run(client._finish(target, 1, edit=False))

    assert "Review complete · scheduled for tomorrow" in target.text
    assert "###" not in target.text
    assert "**" not in target.text
    assert "Performance Summary" in target.text
    assert "• Weak concepts: routing." in target.text
