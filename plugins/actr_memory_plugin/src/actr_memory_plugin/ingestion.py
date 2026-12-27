"""Load memories from files, directories, and session transcripts."""

import uuid
from pathlib import Path
from typing import Any

from ananta.error_handling import FrameworkError
from ananta.services.memory_service.actr import (
    chunk_code_file,
    chunk_document,
)

from .memorization import Memorization
from .record_helpers import (
    build_learn_result,
)
from .records import MemoryRecords


class Ingestion:
    """Load memories from files, directories, and session transcripts."""

    # File extensions that should use code-aware chunking
    CODE_EXTENSIONS = {
        ".py",
        ".js",
        ".ts",
        ".tsx",
        ".jsx",  # Python, JavaScript, TypeScript
        ".java",
        ".kt",
        ".scala",  # JVM languages
        ".go",
        ".rs",
        ".c",
        ".cpp",
        ".h",
        ".hpp",  # Systems languages
        ".rb",
        ".php",
        ".swift",
        ".m",  # Other popular languages
        ".sh",
        ".bash",
        ".zsh",  # Shell scripts
        ".sql",
        ".graphql",  # Query languages
        ".yaml",
        ".yml",
        ".toml",
        ".json",  # Config files (structured)
    }

    # Directories to always skip during ingestion (standard .gitignore patterns)
    IGNORED_DIRS = {
        # Virtual environments
        "venv",
        ".venv",
        "env",
        ".env",
        "virtualenv",
        # Python
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "*.egg-info",
        ".eggs",
        "dist",
        "build",
        # Node
        "node_modules",
        ".npm",
        # Git
        ".git",
        # IDE
        ".idea",
        ".vscode",
        ".vs",
        # OS
        ".DS_Store",
        # Test/coverage
        ".coverage",
        "htmlcov",
        ".tox",
    }

    def __init__(self, actr_enabled: bool, records: MemoryRecords, memorization: Memorization) -> None:
        self.actr_enabled = actr_enabled
        self._records = records
        self._memorization = memorization

    def learn(
        self,
        path: str,
        pattern: str = "*.md",
        recursive: bool = True,
        memorize: bool = False,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Ingest knowledge from files, optionally memorizing it all."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )

        file_path = Path(path).expanduser()
        if not file_path.exists():
            raise FrameworkError(
                message=f"Path not found: {path}",
                error_code="memory.path_not_found",
            )

        tags = tags or []
        memory_ids, skipped_count = self._ingest_path(file_path, pattern, recursive, tags)
        memorized_count = self._memorize_all(memory_ids) if memorize else 0

        return build_learn_result(path, memory_ids, skipped_count, memorized_count, memorize)

    def _ingest_path(self, file_path: Path, pattern: str, recursive: bool, tags: list[str]) -> tuple[list[str], int]:
        """Ingest files from path. Returns (memory_ids, skipped_count)."""
        if file_path.is_file():
            return self._ingest_single_file(file_path, tags)
        return self._ingest_directory(file_path, pattern, recursive, tags)

    def _ingest_single_file(self, file_path: Path, tags: list[str]) -> tuple[list[str], int]:
        """Ingest a single file."""
        if self._should_skip_path(file_path):
            return [], 1
        result = self._ingest_file(file_path, tags)
        if "error" in result:
            return [], 0
        return result.get("memory_ids", []), 0

    def _ingest_directory(self, dir_path: Path, pattern: str, recursive: bool, tags: list[str]) -> tuple[list[str], int]:
        """Ingest files from a directory."""
        files = list(dir_path.rglob(pattern)) if recursive else list(dir_path.glob(pattern))

        memory_ids: list[str] = []
        skipped_count = 0

        for f in files:
            if self._should_skip_path(f):
                skipped_count += 1
                continue
            result = self._ingest_file(f, tags)
            if "error" not in result:
                memory_ids.extend(result.get("memory_ids", []))

        return memory_ids, skipped_count

    def _memorize_all(self, memory_ids: list[str]) -> int:
        """Add all memory IDs to memorization queue. Returns count memorized."""
        count = 0
        for mid in memory_ids:
            try:
                self._memorization.memorize(memory_id=mid)
                count += 1
            except FrameworkError:
                pass  # Skip if already memorizing
        return count

    def _should_skip_path(self, path: Path) -> bool:
        """Check if a path should be skipped during ingestion."""
        # Skip hidden files/directories (starting with .)
        for part in path.parts:
            if part.startswith(".") and part not in {".", ".."}:
                return True
            # Skip ignored directory names
            if part in self.IGNORED_DIRS:
                return True
            # Skip venv-like directories (contains 'venv' in name)
            if "venv" in part.lower():
                return True
        return False

    def _ingest_file(
        self,
        file_path: Path,
        tags: list[str],
    ) -> dict[str, Any]:
        """Ingest a single file as memories.

        Uses code-aware chunking for source code files, which breaks at
        function/class boundaries instead of paragraph breaks.
        """
        try:
            content = file_path.read_text(encoding="utf-8")
        except Exception as e:
            raise FrameworkError(
                message=f"Failed to read file {file_path}: {e}",
                error_code="memory.file_read_error",
            ) from e

        if not content.strip():
            return {"memory_ids": []}

        # Use code-aware chunking for source code files
        suffix = file_path.suffix.lower()
        if suffix in self.CODE_EXTENSIONS:
            chunks = chunk_code_file(
                content=content,
                source_file=str(file_path),
            )
        else:
            chunks = chunk_document(
                content=content,
                source_file=str(file_path),
            )

        memory_ids = []
        file_tags = tags + [f"source:{file_path.name}"]

        for chunk in chunks:
            result = self._records.remember(
                content=chunk["content"],
                tags=file_tags,
                source_file=str(file_path),
            )
            memory_ids.append(result["memory_id"])

        return {"memory_ids": memory_ids}

    def ingest_session(
        self,
        transcript: str,
        session_id: str | None = None,
        chunk_by_turns: bool = True,
    ) -> dict[str, Any]:
        """Ingest a conversation transcript as episodic memories."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )

        if not transcript or not transcript.strip():
            raise FrameworkError(
                message="Transcript is required",
                error_code="memory.validation_error",
            )

        session_id = session_id or str(uuid.uuid4())

        if chunk_by_turns:
            from ananta.services.memory_service.actr.chunking import chunk_by_turns as split_turns

            chunks = split_turns(transcript)
        else:
            chunk_data = chunk_document(transcript)
            chunks = [c["content"] for c in chunk_data]

        memory_ids = []
        for chunk in chunks:
            if not chunk.strip():
                continue
            result = self._records.remember(
                content=chunk,
                session_id=session_id,
                tags=["conversation", f"session:{session_id}"],
            )
            memory_ids.append(result["memory_id"])

        return {
            "transcript_session_id": session_id,
            "memories_created": len(memory_ids),
            "memory_ids": memory_ids,
        }
