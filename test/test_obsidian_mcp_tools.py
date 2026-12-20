from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.service.obsidian_service import ObsidianService


class SectionRepository:
    def __init__(self, file_path: str, heading: str):
        self.section = {
            "section_id": 7,
            "file_path": file_path,
            "heading": heading,
            "note_title": "Example",
            "review_stage": "novice",
            "mastery_score": 0.1,
            "next_review_date": "2026-12-20",
            "review_count": 0,
        }

    def fetch_section(self, section_id: int) -> dict | None:
        return self.section if section_id == self.section["section_id"] else None


def make_service(vault: Path, file_path: str, heading: str) -> ObsidianService:
    service = ObsidianService.__new__(ObsidianService)
    service.note_repo = SectionRepository(file_path, heading)
    service.vault_root = vault.resolve()
    service._file_locks = {}
    service._file_locks_guard = threading.Lock()
    service.handle_note_modified = Mock()
    return service


def test_add_section_note_appends_callout_without_changing_heading_tree(tmp_path: Path):
    note = tmp_path / "Example.md"
    note.write_text(
        "---\ntitle: Example\n---\n"
        "# Intro\nOpening text.\n\n"
        "## Target\nOriginal section text.\n"
        "### Child\nChild section text.\n\n"
        "## Later\nLater section text.\n",
        encoding="utf-8",
    )
    service = make_service(tmp_path, "Example.md", "Intro › Target")
    before = service._parse_section_records(service._read_snapshot("Example.md").content)

    result = service.add_section_note(7, "Remember this.\n# This must stay quoted.")

    source = note.read_text(encoding="utf-8")
    after = service._parse_section_records(service._read_snapshot("Example.md").content)
    assert result["note_added"] is True
    assert "Original section text." in source
    assert "> [!note] Cerebro note\n> Remember this.\n> # This must stay quoted." in source
    assert [item.heading for item in after] == [item.heading for item in before]
    assert source.index("> [!note] Cerebro note") < source.index("### Child")
    service.handle_note_modified.assert_called_once_with(note)


def test_get_section_content_reads_current_source(tmp_path: Path):
    (tmp_path / "Example.md").write_text(
        "## Target\nUpdated directly in Obsidian.\n", encoding="utf-8",
    )
    service = make_service(tmp_path, "Example.md", "Target")

    result = service.get_section_content(7)

    assert result["content"] == "Updated directly in Obsidian."
    assert result["file_path"] == "Example.md"
    assert "embedding" not in result


def test_vault_tree_lists_markdown_and_rejects_paths_outside_vault(tmp_path: Path):
    folder = tmp_path / "Notes"
    folder.mkdir()
    (folder / "one.md").write_text("# One", encoding="utf-8")
    (folder / "skip.txt").write_text("not a note", encoding="utf-8")
    hidden = tmp_path / ".private"
    hidden.mkdir()
    (hidden / "secret.md").write_text("# Secret", encoding="utf-8")
    service = make_service(tmp_path, "Notes/one.md", "One")

    result = service.get_vault_tree()

    assert result["entries"] == [{
        "name": "Notes",
        "path": "Notes",
        "type": "folder",
        "children": [{"name": "one.md", "path": "Notes/one.md", "type": "note"}],
    }]
    with pytest.raises(ValueError, match="outside"):
        service.get_vault_tree("../")


def test_get_note_sections_resolves_vault_relative_path(tmp_path: Path):
    note = SimpleNamespace(id=3, title="Example", status="active")
    sections = [
        SimpleNamespace(
            section_id=7, heading="Intro › Target", heading_depth=2,
            review_stage="novice", mastery_score=0.1,
            next_review_date="2026-12-20", review_count=0, status="active",
        ),
        SimpleNamespace(
            section_id=8, heading="Removed", heading_depth=2,
            review_stage="novice", mastery_score=0.1,
            next_review_date="2026-12-20", review_count=0, status="removed",
        ),
    ]
    service = make_service(tmp_path, "Example.md", "Intro › Target")
    service.note_repo.fetch_note_by_file_path = lambda path: note
    service.note_repo.fetch_sections_by_note_id = lambda note_id: sections

    result = service.get_note_sections("Example.md")

    assert result["file_path"] == "Example.md"
    assert [section["section_id"] for section in result["sections"]] == [7]
