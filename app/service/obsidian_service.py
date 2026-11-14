from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import frontmatter

from app.client.embedding.mlx_embedder import MLXEmbeddingClient
from app.client.embedding.ollama_embedder import OllamaEmbeddingClient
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
    sections: dict[str, str]


class ObsidianService:
    """Parse, embed, and synchronize Obsidian Markdown notes."""

    def __init__(self, note_repo: NoteRepository | None = None, ollama_embedder: Any | None = None):
        self.note_repo = note_repo or NoteRepository()
        self.vault_root = Path(AppSettings().watchdog.vault_path).expanduser().resolve()
        self._file_locks: dict[str, threading.RLock] = {}
        self._file_locks_guard = threading.Lock()
        self._worker_stop = threading.Event()
        self._worker_wakeup = threading.Event()
        self._worker_thread: threading.Thread | None = None

        if ollama_embedder is not None:
            self.ollama_embedder = ollama_embedder
        else:
            settings = AppSettings().llm
            if settings.embedding_provider.lower() == "mlx":
                self.ollama_embedder = MLXEmbeddingClient(
                    settings.mlx_embedding_model_path,
                    batch_size=settings.mlx_embedding_batch_size,
                    max_length=settings.mlx_embedding_max_length,
                )
            else:
                self.ollama_embedder = OllamaEmbeddingClient()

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
            sections=self._parse_sections(content),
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

    def _parse_sections(self, content: str) -> dict[str, str]:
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
            return {"Overview": content.strip()}

        sections: dict[str, str] = {}
        intro_content = content[:matches[0][0]].strip()
        if intro_content:
            sections["Overview"] = intro_content

        hierarchy: list[tuple[int, str]] = []
        for index, (_, heading_end, level, title) in enumerate(matches):
            hierarchy = [(depth, name) for depth, name in hierarchy if depth < level]
            hierarchy.append((level, title))
            heading_title = " › ".join(name for _, name in hierarchy)
            end_pos = matches[index + 1][0] if index + 1 < len(matches) else len(content)
            body = content[heading_end:end_pos].strip()
            if heading_title in sections:
                suffix = 2
                while f"{heading_title} ({suffix})" in sections:
                    suffix += 1
                heading_title = f"{heading_title} ({suffix})"
            sections[heading_title] = body
        return sections

    def _build_section_models(
        self, snapshot: NoteSnapshot, note: Note | None
    ) -> tuple[Note, list[NoteSection], list[int]]:
        now = datetime.now()
        existing_sections = self.note_repo.fetch_sections_by_note_id(note.id) if note and note.id else []
        existing_by_heading = {section.heading: section for section in existing_sections}
        deleted_ids = [
            section.section_id
            for heading, section in existing_by_heading.items()
            if heading not in snapshot.sections and section.section_id is not None
        ]
        sections: list[NoteSection] = []

        for heading, body in snapshot.sections.items():
            old = existing_by_heading.get(heading)
            content_changed = old is None or (old.content or "") != body
            model_changed = old is None or old.embedding_model != self.ollama_embedder.model

            if old is not None and not content_changed and not model_changed and old.embedding:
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
                note_id=note.id if note and note.id else 0,
                heading=heading,
                content=body,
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
        return note_model, sections, deleted_ids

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
