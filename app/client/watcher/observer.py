from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers.polling import PollingObserver

from app.config import watchdog_config
from app.logging_config import setup_logging

logger = setup_logging()


class VaultObserver:
    """Debounced, asynchronous Markdown watcher for an Obsidian vault."""

    def __init__(
        self,
        on_modified_callback: Optional[Callable[[Path], None]] = None,
        on_created_callback: Optional[Callable[[Path], None]] = None,
        on_deleted_callback: Optional[Callable[[Path], None]] = None,
        on_moved_callback: Optional[Callable[[Path, Path], None]] = None,
    ):
        config = watchdog_config()
        self.folder_path = Path(config.vault_path or config.vault_folder_path).expanduser().resolve()
        self.debounce_seconds = max(0.0, config.debounce_seconds)
        self.observer = PollingObserver(timeout=config.poll_interval_seconds)
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vault-ingest")

        self._custom_modified = on_modified_callback
        self._custom_created = on_created_callback
        self._custom_deleted = on_deleted_callback
        self._custom_moved = on_moved_callback
        self._timers: dict[str, threading.Timer] = {}
        self._timers_lock = threading.Lock()

        self.event_handler = FileSystemEventHandler()
        self.event_handler.on_modified = self._handle_modified
        self.event_handler.on_created = self._handle_created
        self.event_handler.on_deleted = self._handle_deleted
        self.event_handler.on_moved = self._handle_moved

    def _is_markdown_file(self, path: Path) -> bool:
        """Accept visible Markdown files inside the configured vault only."""
        if path.suffix.lower() != ".md" or path.name.startswith("."):
            return False
        try:
            relative_parts = path.resolve().relative_to(self.folder_path).parts
        except ValueError:
            return False
        return not any(part.startswith(".") for part in relative_parts)

    def _dispatch(self, key: str, callback: Callable, *args: object) -> None:
        with self._timers_lock:
            self._timers.pop(key, None)
        try:
            self.executor.submit(self._invoke, callback, *args)
        except RuntimeError:
            logger.warning("Ignoring vault event after observer shutdown: %s", key)

    @staticmethod
    def _invoke(callback: Callable, *args: object) -> None:
        try:
            callback(*args)
        except Exception:
            logger.exception("Error processing vault event for %s", args)

    def _schedule(self, key: str, callback: Optional[Callable], *args: object) -> None:
        if callback is None:
            return
        with self._timers_lock:
            previous = self._timers.get(key)
            if previous is not None:
                previous.cancel()
            timer = threading.Timer(
                self.debounce_seconds,
                self._dispatch,
                args=(key, callback, *args),
            )
            timer.daemon = True
            self._timers[key] = timer
            timer.start()

    def _handle_modified(self, event: FileSystemEvent):
        if event.is_directory:
            return
        path = Path(event.src_path)
        if not self._is_markdown_file(path):
            return
        if self._custom_modified:
            self._schedule(f"path:{path.resolve()}", self._custom_modified, path)
        else:
            self.on_modified(event)

    def _handle_created(self, event: FileSystemEvent):
        if event.is_directory:
            return
        path = Path(event.src_path)
        if not self._is_markdown_file(path):
            return
        if self._custom_created:
            self._schedule(f"path:{path.resolve()}", self._custom_created, path)
        else:
            self.on_created(event)

    def _handle_deleted(self, event: FileSystemEvent):
        if event.is_directory:
            return
        path = Path(event.src_path)
        if not self._is_markdown_file(path):
            return
        if self._custom_deleted:
            self._schedule(f"path:{path.resolve()}", self._custom_deleted, path)
        else:
            self.on_deleted(event)

    def _handle_moved(self, event: FileSystemEvent):
        if event.is_directory:
            return
        old_path = Path(event.src_path)
        new_path = Path(getattr(event, "dest_path", ""))
        old_valid = self._is_markdown_file(old_path)
        new_valid = self._is_markdown_file(new_path)
        if not old_valid and not new_valid:
            return

        if self._custom_moved and old_valid and new_valid:
            self._schedule(
                f"move:{old_path.resolve()}->{new_path.resolve()}",
                self._custom_moved,
                old_path,
                new_path,
            )
            return

        # Backward-compatible fallback when no move callback is configured.
        if old_valid and self._custom_deleted:
            self._schedule(f"path:{old_path.resolve()}", self._custom_deleted, old_path)
        if new_valid and self._custom_created:
            self._schedule(f"path:{new_path.resolve()}", self._custom_created, new_path)

    def start(self):
        if not self.folder_path.is_dir():
            raise ValueError(f"Vault folder path does not exist: {self.folder_path}")
        self.observer.schedule(event_handler=self.event_handler, path=str(self.folder_path), recursive=True)
        self.observer.start()
        logger.info("Observer started; watching %s", self.folder_path)

    def stop(self):
        self.observer.stop()
        self.observer.join()
        with self._timers_lock:
            timers = list(self._timers.values())
            self._timers.clear()
        for timer in timers:
            timer.cancel()
        self.executor.shutdown(wait=True, cancel_futures=True)
        logger.info("Observer stopped")

    def on_modified(self, event: FileSystemEvent):
        logger.info("File modified: %s", event.src_path)

    def on_created(self, event: FileSystemEvent):
        logger.info("File created: %s", event.src_path)

    def on_deleted(self, event: FileSystemEvent):
        logger.info("File deleted: %s", event.src_path)
