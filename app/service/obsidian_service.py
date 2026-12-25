from __future__ import annotations

import hashlib
import difflib
import os
import re
import stat
import threading
import time
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import frontmatter

from app.client.embedding.mlx_embedder import MLXEmbeddingClient
from app.client.embedding.ollama_embedder import OllamaEmbeddingClient
from app.client.embedding.gemini_embedder import GeminiEmbeddingClient
from app.clock import today
from app.config import AppSettings
from app.logging_config import setup_logging
from app.model.postgresdb_schema import MasteryStage, Note, NoteSection
from app.repository.note_repository import NoteRepository

logger = setup_logging()


@dataclass(frozen=True)
class NoteSnapshot:
    file_path: Path
    canonical_path: str
    title: str
    topic: str
    tags: list[str]
    content: str
    source_hash: str
    sections: list["ParsedSection"]


@dataclass(frozen=True)
class ParsedSection:
    heading: str
    content: str
    content_hash: str
    heading_depth: int
    source_order: int
    content_start: int = 0
    content_end: int = 0


class ObsidianService:
    """Parse, embed, and synchronize Obsidian Markdown notes."""

    def __init__(self, note_repo: NoteRepository | None = None, ollama_embedder: Any | None = None):
        self.note_repo = note_repo or NoteRepository()
        settings = AppSettings().llm
        self.vault_root = Path(AppSettings().watchdog.vault_path).expanduser().resolve()
        self._file_locks: dict[str, threading.RLock] = {}
        self._file_locks_guard = threading.Lock()
        self._worker_stop = threading.Event()
        self._worker_wakeup = threading.Event()
        self._worker_thread: threading.Thread | None = None

        if ollama_embedder is not None:
            self.ollama_embedder = ollama_embedder
        else:
            if settings.embedding_provider.lower() == "mlx":
                self.ollama_embedder = MLXEmbeddingClient(
                    settings.mlx_embedding_model_path,
                    batch_size=settings.mlx_embedding_batch_size,
                    max_length=settings.mlx_embedding_max_length,
                )
            elif settings.embedding_provider.lower() == "gemini":
                self.ollama_embedder = GeminiEmbeddingClient()
            else:
                self.ollama_embedder = OllamaEmbeddingClient()
        logger.info(
            "Embedding provider selected | provider=%s | model=%s",
            settings.embedding_provider if ollama_embedder is None else "injected",
            getattr(self.ollama_embedder, "model", type(self.ollama_embedder).__name__),
        )

    def _canonical_path(self, note_path: Path | str) -> str:
        """Return a stable vault-relative POSIX path for database identity."""
        path = self._resolve_path(note_path)
        try:
            relative = path.relative_to(self.vault_root)
        except ValueError as exc:
            raise ValueError(f"Note is outside the configured vault: {path}") from exc
        return relative.as_posix()

    def _resolve_path(self, note_path: Path | str) -> Path:
        path = Path(note_path).expanduser()
        if not path.is_absolute():
            path = self.vault_root / path
        return path.resolve()

    def _lock_for(self, canonical_path: str) -> threading.RLock:
        with self._file_locks_guard:
            return self._file_locks.setdefault(canonical_path, threading.RLock())

    def start_ingestion_worker(self) -> None:
        """Start the durable retry worker and recover abandoned leases."""
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self.note_repo.recover_stale_ingestion_jobs()
        self._worker_stop.clear()
        self._worker_thread = threading.Thread(
            target=self._ingestion_worker_loop,
            name="ingestion-retry-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def stop_ingestion_worker(self) -> None:
        self._worker_stop.set()
        self._worker_wakeup.set()
        if self._worker_thread:
            self._worker_thread.join(timeout=10)
        self._worker_thread = None

    def _enqueue_path(self, note_path: Path | str) -> int:
        canonical_path = self._canonical_path(note_path)
        job_id = self.note_repo.enqueue_ingestion_job(canonical_path)
        self._worker_wakeup.set()
        return job_id

    def _ingestion_worker_loop(self) -> None:
        while not self._worker_stop.is_set():
            jobs = self.note_repo.claim_ingestion_jobs(limit=4)
            if not jobs:
                self._worker_wakeup.wait(timeout=2.0)
                self._worker_wakeup.clear()
                continue

            for job in jobs:
                if self._worker_stop.is_set():
                    return
                try:
                    self._ingest_path(job["file_path"])
                except FileNotFoundError:
                    self.handle_note_deleted(job["file_path"])
                    self.note_repo.mark_ingestion_job_deleted(job["file_path"])
                except Exception as exc:
                    delay = min(3600, 5 * (2 ** max(0, int(job["attempts"]))))
                    logger.exception(
                        "Ingestion job %s failed; retrying in %ss: %s",
                        job["job_id"], delay, exc,
                    )
                    self.note_repo.fail_ingestion_job(job["job_id"], str(exc), delay)

    def _read_snapshot(self, note_path: Path | str) -> NoteSnapshot:
        """Read and parse one immutable file snapshot."""
        path = self._resolve_path(note_path)
        if not path.is_file():
            raise FileNotFoundError(f"Markdown note not found: {path}")

        raw = b""
        for attempt in range(3):
            before = path.stat()
            raw = path.read_bytes()
            after = path.stat()
            if (
                before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
            ):
                break
            if attempt == 2:
                raise RuntimeError(f"Note is still changing: {path}")
            time.sleep(0.05 * (attempt + 1))
        source_hash = hashlib.sha256(raw).hexdigest()
        try:
            post = frontmatter.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ValueError(f"Note is not valid UTF-8: {path}") from exc
        except Exception as exc:
            raise ValueError(f"Could not parse frontmatter in {path}: {exc}") from exc

        metadata = post.metadata if isinstance(post.metadata, dict) else {}
        title, topic, tags = self._clean_metadata(metadata, path.stem)
        content = post.content or ""
        return NoteSnapshot(
            file_path=path,
            canonical_path=self._canonical_path(path),
            title=title,
            topic=topic,
            tags=tags,
            content=content,
            source_hash=source_hash,
            sections=self._parse_section_records(content),
        )

    def _find_existing_note(self, snapshot: NoteSnapshot) -> Note | None:
        """Find canonical records and migrate legacy absolute-path records."""
        note = self.note_repo.fetch_note_by_file_path(snapshot.canonical_path)
        if note is not None:
            return note

        legacy = self.note_repo.fetch_note_by_file_path(str(snapshot.file_path))
        if legacy is not None and legacy.id is not None:
            self.note_repo.update_note_file_path(legacy.id, snapshot.canonical_path)
            legacy.file_path = snapshot.canonical_path
            return legacy
        return None

    @staticmethod
    def _normalize_section_content(content: str) -> str:
        return "\n".join(line.rstrip() for line in content.replace("\r\n", "\n").splitlines()).strip()

    @classmethod
    def _section_content_hash(cls, content: str) -> str:
        return hashlib.sha256(cls._normalize_section_content(content).encode("utf-8")).hexdigest()

    def _parse_section_records(self, content: str) -> list[ParsedSection]:
        """Split Markdown into heading-based sections, ignoring fenced code."""
        heading_pattern = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$", re.MULTILINE)
        matches: list[tuple[int, int, int, str]] = []
        fenced: str | None = None
        offset = 0

        for line in content.splitlines(keepends=True):
            fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if fence_match:
                fence_token = fence_match.group(1)[0]
                if fenced is None:
                    fenced = fence_token
                elif fenced == fence_token:
                    fenced = None
            if fenced is None:
                match = heading_pattern.match(line.rstrip("\r\n"))
                if match:
                    matches.append((offset, offset + match.end(), len(match.group(1)), match.group(2).strip()))
            offset += len(line)

        if not matches:
            body = content.strip()
            return [ParsedSection(
                "Overview", body, self._section_content_hash(body), 0, 0, 0, len(content),
            )]

        sections: list[ParsedSection] = []
        used_headings: set[str] = set()
        intro_content = content[:matches[0][0]].strip()
        if intro_content:
            sections.append(ParsedSection(
                "Overview", intro_content, self._section_content_hash(intro_content), 0, 0,
                0, matches[0][0],
            ))
            used_headings.add("Overview")

        hierarchy: list[tuple[int, str]] = []
        for index, (_, heading_end, level, title) in enumerate(matches):
            hierarchy = [(depth, name) for depth, name in hierarchy if depth < level]
            hierarchy.append((level, title))
            heading_title = " › ".join(name for _, name in hierarchy)
            end_pos = matches[index + 1][0] if index + 1 < len(matches) else len(content)
            body = content[heading_end:end_pos].strip()
            if heading_title in used_headings:
                suffix = 2
                while f"{heading_title} ({suffix})" in used_headings:
                    suffix += 1
                heading_title = f"{heading_title} ({suffix})"
            used_headings.add(heading_title)
            sections.append(ParsedSection(
                heading_title, body, self._section_content_hash(body), level, len(sections),
                heading_end, end_pos,
            ))
        return sections

    def get_vault_tree(self, relative_path: str = "", max_depth: int = 3) -> dict:
        """Return a bounded tree of visible folders and Markdown notes."""
        if not 0 <= max_depth <= 8:
            raise ValueError("max_depth must be between 0 and 8")

        root = self._resolve_path(relative_path or ".")
        try:
            relative_root = root.relative_to(self.vault_root)
        except ValueError as exc:
            raise ValueError("Requested path is outside the configured vault") from exc
        if any(part.startswith(".") for part in relative_root.parts):
            raise ValueError("Hidden vault paths are not available")
        if not root.is_dir():
            raise NotADirectoryError(f"Vault folder not found: {relative_path or '.'}")

        entries_seen = 0
        truncated = False

        def build(folder: Path, depth: int) -> list[dict]:
            nonlocal entries_seen, truncated
            children: list[dict] = []
            try:
                entries = sorted(
                    folder.iterdir(),
                    key=lambda entry: (not entry.is_dir(), entry.name.casefold()),
                )
            except OSError as exc:
                raise RuntimeError(f"Could not read vault folder: {folder}") from exc

            for entry in entries:
                if entry.name.startswith(".") or entry.is_symlink():
                    continue
                is_folder = entry.is_dir()
                if not is_folder and (not entry.is_file() or entry.suffix.lower() != ".md"):
                    continue
                if entries_seen >= 1000:
                    truncated = True
                    break
                entries_seen += 1
                relative_entry = entry.relative_to(self.vault_root).as_posix()
                child = {
                    "name": entry.name,
                    "path": relative_entry,
                    "type": "folder" if is_folder else "note",
                }
                if is_folder:
                    if depth < max_depth:
                        child["children"] = build(entry, depth + 1)
                    else:
                        child["children"] = []
                        try:
                            truncated = truncated or any(
                                not item.name.startswith(".")
                                and not item.is_symlink()
                                and (item.is_dir() or (item.is_file() and item.suffix.lower() == ".md"))
                                for item in entry.iterdir()
                            )
                        except OSError as exc:
                            raise RuntimeError(f"Could not read vault folder: {entry}") from exc
                children.append(child)
            return children

        return {
            "path": relative_root.as_posix() if relative_root.parts else ".",
            "max_depth": max_depth,
            "truncated": truncated,
            "entries": build(root, 0),
        }

    def add_section_note(self, section_id: int, note_text: str) -> dict:
        """Append a blockquote callout to a section without changing its headings."""
        if not note_text.strip():
            raise ValueError("note_text must not be empty")
        section = self.note_repo.fetch_section(section_id)
        if section is None:
            raise ValueError(f"Section {section_id} not found")

        path = self._resolve_path(section["file_path"])
        canonical_path = self._canonical_path(path)
        lock = self._lock_for(canonical_path)
        with lock:
            if not path.is_file():
                raise FileNotFoundError(f"Markdown note not found: {section['file_path']}")
            snapshot = self._read_snapshot(path)
            try:
                source = path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Note is not valid UTF-8: {section['file_path']}") from exc
            if hashlib.sha256(source.encode("utf-8")).hexdigest() != snapshot.source_hash:
                raise RuntimeError(f"Note changed while preparing section note: {section['file_path']}")
            matches = [item for item in snapshot.sections if item.heading == section["heading"]]
            if len(matches) != 1:
                raise ValueError(
                    f"Could not uniquely locate section {section_id} in {section['file_path']}"
                )
            parsed_section = matches[0]
            body_start = source.rfind(snapshot.content) if snapshot.content else len(source)
            if body_start < 0:
                raise RuntimeError(f"Could not locate Markdown body in {section['file_path']}")
            if snapshot.content and source[body_start:body_start + len(snapshot.content)] != snapshot.content:
                raise RuntimeError(f"Markdown body changed while preparing section note: {section['file_path']}")

            insertion = body_start + parsed_section.content_end
            newline = "\r\n" if "\r\n" in source else "\n"
            note_lines = note_text.strip().splitlines()
            quoted_note = newline.join(f"> {line}" if line else ">" for line in note_lines)
            callout = f"> [!note] Cerebro note{newline}{quoted_note}"
            before, after = source[:insertion], source[insertion:]
            separator = "" if before.endswith(newline * 2) else (
                newline if before.endswith(newline) else newline * 2
            )
            suffix = "" if after.startswith(newline) else newline
            updated = before + separator + callout + suffix + after
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as temporary_file:
                    temporary_file.write(updated)
                    temporary_file.flush()
                    os.fsync(temporary_file.fileno())
                os.chmod(temporary_name, stat.S_IMODE(path.stat().st_mode))
                if hashlib.sha256(path.read_bytes()).hexdigest() != snapshot.source_hash:
                    raise RuntimeError(f"Note changed during section-note write: {section['file_path']}")
                os.replace(temporary_name, path)
            except Exception:
                if os.path.exists(temporary_name):
                    os.unlink(temporary_name)
                raise

        self.handle_note_modified(path)
        return {
            "section_id": section_id,
            "file_path": canonical_path,
            "heading": section["heading"],
            "note_added": True,
            "indexing_queued": True,
        }

    def _parse_sections(self, content: str) -> dict[str, str]:
        """Compatibility view of parsed sections for callers that only need text."""
        return {section.heading: section.content for section in self._parse_section_records(content)}

    def get_section_content(self, section_id: int) -> dict:
        """Read a section's current Markdown content from its source note."""
        section = self.note_repo.fetch_section(section_id)
        if section is None:
            raise ValueError(f"Section {section_id} not found")
        snapshot = self._read_snapshot(section["file_path"])
        matches = [item for item in snapshot.sections if item.heading == section["heading"]]
        if len(matches) != 1:
            raise ValueError(
                f"Could not uniquely locate section {section_id} in {section['file_path']}"
            )
        return {
            "section_id": section_id,
            "note_title": section["note_title"],
            "file_path": snapshot.canonical_path,
            "heading": section["heading"],
            "content": matches[0].content,
            "heading_depth": matches[0].heading_depth,
            "review_stage": section["review_stage"],
            "mastery_score": section["mastery_score"],
            "next_review_date": section["next_review_date"],
            "review_count": section["review_count"],
        }

    def get_note_sections(self, relative_path: str) -> dict:
        """List active indexed sections for a vault-relative Markdown note."""
        canonical_path = self._canonical_path(relative_path)
        note = self.note_repo.fetch_note_by_file_path(canonical_path)
        if note is None or note.id is None or note.status != "active":
            raise ValueError(f"Active indexed note not found: {canonical_path}")
        sections = self.note_repo.fetch_sections_by_note_id(note.id)
        return {
            "file_path": canonical_path,
            "note_title": note.title,
            "sections": [
                {
                    "section_id": section.section_id,
                    "heading": section.heading,
                    "heading_depth": section.heading_depth,
                    "review_stage": section.review_stage,
                    "mastery_score": section.mastery_score,
                    "next_review_date": section.next_review_date,
                    "review_count": section.review_count,
                }
                for section in sections
                if section.status == "active"
            ],
        }

    def _match_sections(
        self,
        parsed_sections: list[ParsedSection],
        existing_sections: list[NoteSection],
        aliases: list[dict],
    ) -> tuple[list[tuple[ParsedSection, NoteSection | None]], set[int]]:
        """Match current sections to old rows conservatively, without reassigning mastery."""
        candidates = {
            section.section_id: section
            for section in existing_sections
            if section.section_id is not None
        }
        alias_map: dict[str, set[int]] = {}
        for alias in aliases:
            if alias.get("section_id") in candidates:
                alias_map.setdefault(alias["heading"], set()).add(alias["section_id"])
        used: set[int] = set()
        matches: list[tuple[ParsedSection, NoteSection | None]] = []

        def available(rows: list[NoteSection]) -> list[NoteSection]:
            return [row for row in rows if row.section_id not in used]

        for parsed in parsed_sections:
            old: NoteSection | None = None
            exact = available([row for row in candidates.values() if row.heading == parsed.heading])
            if len(exact) == 1:
                old = exact[0]
            if old is None:
                alias_ids = alias_map.get(parsed.heading, set()) - used
                alias_rows = [candidates[row_id] for row_id in alias_ids]
                if len(alias_rows) == 1:
                    old = alias_rows[0]
            if old is None:
                same_hash = available([
                    row for row in candidates.values()
                    if (row.content_hash or self._section_content_hash(row.content or "")) == parsed.content_hash
                ])
                if len(same_hash) == 1:
                    old = same_hash[0]
            if old is None and parsed.content:
                scored = []
                normalized = self._normalize_section_content(parsed.content)
                for row in available(list(candidates.values())):
                    old_content = self._normalize_section_content(row.content or "")
                    if not old_content:
                        continue
                    score = difflib.SequenceMatcher(None, old_content, normalized).ratio()
                    scored.append((score, row))
                scored.sort(key=lambda item: item[0], reverse=True)
                if scored and scored[0][0] >= 0.90 and (
                    len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.05
                ):
                    old = scored[0][1]
            if old is not None and old.section_id is not None:
                used.add(old.section_id)
            matches.append((parsed, old))
        return matches, {
            section_id for section_id, section in candidates.items()
            if section_id not in used and section.status == "active"
        }

    def _build_section_models(
        self, snapshot: NoteSnapshot, note: Note | None
    ) -> tuple[Note, list[NoteSection], list[int]]:
        now = datetime.now()
        existing_sections = self.note_repo.fetch_sections_by_note_id(note.id) if note and note.id else []
        aliases = self.note_repo.fetch_section_aliases_by_note_id(note.id) if note and note.id else []
        matches, unmatched_ids = self._match_sections(snapshot.sections, existing_sections, aliases)
        sections: list[NoteSection] = []

        for parsed, old in matches:
            heading, body = parsed.heading, parsed.content
            content_changed = old is None or (old.content or "") != body
            heading_changed = old is not None and old.heading != heading
            model_changed = old is None or old.embedding_model != self.ollama_embedder.model

            needs_embedding = old is None or content_changed or heading_changed or model_changed or not old.embedding
            if old is not None and not needs_embedding:
                embedding = old.embedding
                stage = old.review_stage
                mastery_score = old.mastery_score
                next_review_date = old.next_review_date
                last_reviewed_at = old.last_reviewed_at
                review_count = old.review_count
                created_at = old.created_at
            else:
                embedding = self.ollama_embedder.get_document_embedding(f"{heading}\n{body}")
                stage = old.review_stage if old is not None else MasteryStage.NOVICE
                mastery_score = old.mastery_score if old is not None else MasteryStage.NOVICE.stage_weight
                next_review_date = old.next_review_date if old is not None else (
                    today() + timedelta(days=MasteryStage.NOVICE.interval_days)
                )
                last_reviewed_at = old.last_reviewed_at if old is not None else None
                review_count = old.review_count if old is not None else 0
                created_at = old.created_at if old is not None else now

                if old is not None and content_changed and not model_changed and old.embedding:
                    evaluation = self.ollama_embedder.evaluate_subtopic_similarity(old.embedding, embedding)
                    if evaluation["demotion_steps"] > 0:
                        stage = self._demote_stage_by(stage, evaluation["demotion_steps"])
                        mastery_score = stage.stage_weight
                        next_review_date = today() + timedelta(days=stage.interval_days)
                        logger.info(
                            "Subtopic '%s' similarity %.4f; action=%s",
                            heading, evaluation["similarity"], evaluation["action"],
                        )
                elif old is not None and model_changed:
                    logger.info("Re-embedding subtopic '%s' with model %s", heading, self.ollama_embedder.model)

            sections.append(NoteSection(
                section_id=old.section_id if old is not None else None,
                section_uid=(old.section_uid if old and old.section_uid else str(uuid.uuid4())),
                note_id=note.id if note and note.id else 0,
                heading=heading,
                content=body,
                content_hash=parsed.content_hash,
                heading_depth=parsed.heading_depth,
                source_order=parsed.source_order,
                status="active",
                review_stage=stage,
                mastery_score=mastery_score,
                next_review_date=next_review_date,
                last_reviewed_at=last_reviewed_at,
                review_count=review_count,
                embedding=embedding,
                embedding_model=self.ollama_embedder.model,
                created_at=created_at,
                updated_at=now,
            ))

        note_model = Note(
            id=note.id if note else None,
            file_path=snapshot.canonical_path,
            title=snapshot.title,
            topic=snapshot.topic,
            tags=snapshot.tags,
            created_at=note.created_at if note else now,
            updated_at=now,
            status="active",
            source_hash=snapshot.source_hash,
        )
        return note_model, sections, sorted(unmatched_ids)

    def _ingest_path(self, note_path: Path | str) -> bool:
        """Idempotently ingest one note. Returns True when work was committed."""
        snapshot = self._read_snapshot(note_path)
        lock = self._lock_for(snapshot.canonical_path)
        with lock:
            note = self._find_existing_note(snapshot)
            if note and note.source_hash == snapshot.source_hash and note.status == "active":
                self.note_repo.complete_ingestion_job(snapshot.canonical_path, snapshot.source_hash)
                logger.debug("Skipping unchanged note %s", snapshot.canonical_path)
                return False
            note_model, sections, deleted_ids = self._build_section_models(snapshot, note)
            note_id = self.note_repo.sync_note(note_model, sections, deleted_ids)
            self.note_repo.complete_ingestion_job(snapshot.canonical_path, snapshot.source_hash)
            logger.info("Indexed %s as note %s with %s section(s)", snapshot.canonical_path, note_id, len(sections))
            return True

    def sync_vault(self) -> int:
        """Reconcile all visible Markdown files with PostgreSQL."""
        root = self.vault_root
        if not root.is_dir():
            raise ValueError(f"Vault folder path does not exist: {root}")

        indexed = 0
        failed = 0
        filesystem_paths: set[str] = set()
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() != ".md":
                continue
            relative_parts = path.relative_to(root).parts
            if any(part.startswith(".") for part in relative_parts):
                continue
            filesystem_paths.add(Path(*relative_parts).as_posix())
            try:
                if self._ingest_path(path):
                    indexed += 1
            except Exception:
                try:
                    self._enqueue_path(path)
                except Exception:
                    logger.exception("Could not enqueue failed vault file %s", path)
                failed += 1
                logger.exception("Could not index vault file %s", path)

        for note in self.note_repo.fetch_active_notes():
            if note["file_path"] not in filesystem_paths:
                try:
                    self.note_repo.mark_note_deleted(note["note_id"])
                except Exception:
                    failed += 1
                    logger.exception("Could not mark missing note %s as deleted", note["file_path"])

        logger.info("Vault reconciliation completed: %s indexed, %s failed", indexed, failed)
        return indexed

    def handle_note_created(self, note_path: Path | str):
        self._enqueue_path(note_path)

    def handle_note_modified(self, note_path: Path | str):
        self._enqueue_path(note_path)

    def handle_note_moved(self, old_path: Path | str, new_path: Path | str):
        """Preserve note identity and review history across a move."""
        old_canonical = self._canonical_path(old_path)
        new_canonical = self._canonical_path(new_path)
        first, second = sorted((old_canonical, new_canonical))
        with self._lock_for(first), self._lock_for(second):
            note = self.note_repo.fetch_note_by_file_path(old_canonical)
            if note is None:
                note = self.note_repo.fetch_note_by_file_path(str(Path(old_path).expanduser().resolve()))
            if note is not None and note.id is not None:
                self.note_repo.update_note_file_path(note.id, new_canonical)
                logger.info("Moved note identity %s -> %s", old_canonical, new_canonical)
            self._enqueue_path(new_path)

    def _clean_metadata(self, metadata: dict | None, fallback_title: str) -> tuple[str, str, list[str]]:
        meta = metadata if isinstance(metadata, dict) else {}
        raw_title = meta.get("title")
        title = (str(raw_title).strip() if raw_title is not None else "") or fallback_title
        raw_topic = meta.get("topic")
        topic = (str(raw_topic).strip() if raw_topic is not None else "") or "General"
        raw_tags = meta.get("tags")
        if isinstance(raw_tags, list):
            tags = [str(tag).strip() for tag in raw_tags if tag is not None and str(tag).strip()]
        elif isinstance(raw_tags, str) and raw_tags.strip():
            tags = [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
        else:
            tags = []
        return title, topic, tags

    def _demote_stage_by(self, current_stage: MasteryStage, steps: int) -> MasteryStage:
        stage_order = [
            MasteryStage.NOVICE,
            MasteryStage.APPRENTICE,
            MasteryStage.PRACTITIONER,
            MasteryStage.ADEPT,
            MasteryStage.SCHOLAR,
            MasteryStage.EXPERT,
            MasteryStage.MASTER,
        ]
        if steps >= 999:
            return MasteryStage.NOVICE
        current_idx = stage_order.index(current_stage)
        return stage_order[max(0, current_idx - steps)]

    def handle_note_deleted(self, note_path: Path | str):
        """Mark a note deleted without losing its review history."""
        path = self._resolve_path(note_path)
        canonical = self._canonical_path(path)
        with self._lock_for(canonical):
            note = self.note_repo.fetch_note_by_file_path(canonical)
            if note is None:
                note = self.note_repo.fetch_note_by_file_path(str(path))
            if note and note.id is not None:
                self.note_repo.mark_note_deleted(note.id)
                logger.info("Marked note %s as deleted", canonical)
            self.note_repo.mark_ingestion_job_deleted(canonical)
