"""Safely clear generated search knowledge without touching other runtime data."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import time
from pathlib import Path
from uuid import uuid4


logger = logging.getLogger(__name__)
_DETACHED_PREFIX = ".threads-reset-"


class KnowledgeRetention:
    """Own only ``runtime/knowledge/threads`` and clear it atomically.

    Vector indexes, embedding caches, SQLite job history, models, and every
    sibling of the knowledge directory are deliberately outside this class.
    """

    def __init__(self, root: Path):
        self.root = root.resolve()

    @staticmethod
    def _is_link_or_reparse(path: Path) -> bool:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )

    def _managed_child(self, path: Path, *, detached: bool = False) -> bool:
        expected_name = path.name.startswith(_DETACHED_PREFIX) if detached else path.name == "threads"
        return expected_name and path.parent.resolve() == self.root

    def cleanup_detached(self) -> None:
        if not self.root.exists():
            return
        for path in self.root.iterdir():
            if not self._managed_child(path, detached=True):
                continue
            try:
                if self._is_link_or_reparse(path):
                    logger.error("Refusing to remove linked knowledge reset path: %s", path)
                    continue
                shutil.rmtree(path)
            except FileNotFoundError:
                continue
            except OSError:
                # Windows can temporarily hold an open JSON file. Keep the
                # detached directory and retry it on the next weekly pass.
                logger.exception("Could not remove detached knowledge directory: %s", path)

    @staticmethod
    def detached_file_count(root: Path) -> int:
        return sum(len(filenames) for _, _, filenames in os.walk(root, followlinks=False))

    def detach_all_threads(self) -> Path | None:
        """Atomically replace the live thread tree and return its old path."""
        self.root.mkdir(parents=True, exist_ok=True)
        threads = self.root / "threads"
        if not self._managed_child(threads):
            raise ValueError("unsafe knowledge threads path")
        if not threads.exists():
            threads.mkdir()
            return None
        if self._is_link_or_reparse(threads):
            raise ValueError("knowledge threads path must not be a link or reparse point")

        detached = self.root / f"{_DETACHED_PREFIX}{time.time_ns()}-{uuid4().hex}"
        threads.replace(detached)
        try:
            threads.mkdir()
        except Exception:
            detached.replace(threads)
            raise
        return detached

    def clear_all_threads(self) -> int:
        """Replace the threads directory, then remove its detached old tree.

        Renaming first makes new requests see either the complete old tree or
        a new empty tree; they never observe a half-deleted directory.
        """

        detached = self.detach_all_threads()
        removed_files = self.detached_file_count(detached) if detached else 0
        self.cleanup_detached()
        logger.info("Weekly knowledge reset cleared %d files", removed_files)
        return removed_files
