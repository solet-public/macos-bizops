"""Import and export memory files under configured roots."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ananta.error_handling import FrameworkError

from .constants import CONFIG_KEY_EXPORT_ALLOWED_ROOTS, PLUGIN_NAME
from .constants import backend_logger as logger
from .embedder import MemoryEmbedder
from .export_containment import assert_path_within_allowed_roots
from .memory_store import (
    find_memories_by_tag,
    get_all_memories,
    get_memory,
    save_memory,
    store_memory_vectors,
)
from .record_helpers import (
    filter_memories_by_all_tags,
    normalize_tags,
)


class MemoryTransfer:
    """Import and export memory files under configured roots."""

    def __init__(self, state_service: Any, vector_service: Any | None, embedding_service: Any | None, actr_enabled: bool, embedder: MemoryEmbedder, export_allowed_roots: list[str] | None) -> None:
        self.state_service = state_service
        self.vector_service = vector_service
        self.embedding_service = embedding_service
        self.actr_enabled = actr_enabled
        self._embedder = embedder
        self.export_allowed_roots = export_allowed_roots or []

    def export_memories(
        self,
        file_path: str | None = None,
        include_archived: bool = False,
        include_embeddings: bool = False,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        """Export memories to a JSON file under an operator-allowed root.

        ``tags`` filters with ALL semantics (a record must carry EVERY listed
        tag), matching recall's tag filter, so a per-origin export —
        ``["agent_memory", "agent_memory:origin:X"]`` — yields only origin X's
        projection records and never another origin's (the cross-agent
        hydrate-leak guard). ``file_path`` (or the auto-generated default) must
        resolve under a configured ``export_allowed_roots`` entry; an unset roots
        list REFUSES the export.
        """
        status_filter = None if include_archived else "active"
        if not tags:
            filtered = get_all_memories(self.state_service, status=status_filter)
        elif "" in tags:
            filtered = []
        else:
            tagged = find_memories_by_tag(self.state_service, tags[0], status=status_filter)
            filtered = filter_memories_by_all_tags(tagged, tags)

        # Strip internal-only fields from the exported copy.
        export_data = []
        for memory in filtered:
            mem_copy = dict(memory)
            mem_copy.pop("_current_strength", None)
            export_data.append(mem_copy)

        output_path = Path(self._resolve_and_gate_export_path(file_path))

        # Write
        try:
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "version": "1.0",
                        "exported_at": datetime.now(UTC).isoformat(),
                        "memory_count": len(export_data),
                        "memories": export_data,
                    },
                    f,
                    indent=2,
                )
        except Exception as e:
            raise FrameworkError(
                message=f"Failed to write export file: {e}",
                error_code="memory.export_error",
            ) from e

        return {
            "file_path": str(output_path),
            "memory_count": len(export_data),
        }

    def _resolve_and_gate_export_path(self, file_path: str | None) -> str:
        """Resolve the export path and gate it against ``export_allowed_roots``.

        When no path is given, auto-generate a timestamped file under the first
        allowed root (so the convenience default still lands somewhere sanctioned);
        with no roots configured, the containment gate refuses.
        """
        if file_path is None and self.export_allowed_roots:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            first_root = os.path.realpath(os.path.expandvars(os.path.expanduser(self.export_allowed_roots[0])))
            file_path = os.path.join(first_root, f"actr_memory_export_{timestamp}.json")
        return assert_path_within_allowed_roots(
            file_path or "",
            self.export_allowed_roots,
            config_key=CONFIG_KEY_EXPORT_ALLOWED_ROOTS,
            plugin_name=PLUGIN_NAME,
        )

    def import_memories(
        self,
        file_path: str,
        regenerate_embeddings: bool = True,
    ) -> dict[str, Any]:
        """Import memories from JSON file."""
        if not self.actr_enabled:
            raise FrameworkError(
                message="ACT-R memory not enabled. Requires vector_service and embedding_service.",
                error_code="memory.actr_not_enabled",
            )
        assert self.embedding_service is not None
        assert self.vector_service is not None

        data = self._load_import_file(file_path)

        imported, skipped = self._import_memory_list(data.get("memories", []))

        return {
            "imported": imported,
            "skipped": skipped,
            "total_in_file": len(data.get("memories", [])),
        }

    def _load_import_file(self, file_path: str) -> dict[str, Any]:
        """Load and parse import file (path gated against export_allowed_roots)."""
        input_path = Path(
            assert_path_within_allowed_roots(
                file_path,
                self.export_allowed_roots,
                config_key=CONFIG_KEY_EXPORT_ALLOWED_ROOTS,
                plugin_name=PLUGIN_NAME,
            )
        )
        if not input_path.exists():
            raise FrameworkError(
                message=f"File not found: {file_path}",
                error_code="memory.file_not_found",
            )

        try:
            with open(input_path, encoding="utf-8") as f:
                result: dict[str, Any] = json.load(f)
                return result
        except Exception as e:
            raise FrameworkError(
                message=f"Failed to read import file: {e}",
                error_code="memory.import_error",
            ) from e

    def _import_memory_list(self, memories: list[dict[str, Any]]) -> tuple[int, int]:
        """Import a list of memories. Returns (imported, skipped)."""
        imported = 0
        skipped = 0

        for memory in memories:
            if get_memory(self.state_service, memory.get("id", "")):
                skipped += 1
                continue

            if self._import_single_memory(memory):
                imported += 1

        return imported, skipped

    def _import_single_memory(self, memory: dict[str, Any]) -> bool:
        """Import a single memory with embedding. Returns True on success."""
        if self.vector_service is None:
            logger.error("Vector service not available for import")
            return False

        try:
            embeddings = self._embedder.embed_segments(memory["content"], tags=normalize_tags(memory.get("tags")))
        except FrameworkError as e:
            logger.error(f"Failed to generate embedding for import: {e}")
            return False

        try:
            store_memory_vectors(
                self.vector_service,
                memory["id"],
                embeddings,
                {
                    "memory_type": memory.get("memory_type", "episodic"),
                    "status": memory.get("status", "active"),
                    "created_at": memory.get("created_at", ""),
                },
            )
        except Exception as e:
            logger.error(f"Failed to store vector for import: {e}")
            return False

        save_memory(self.state_service, memory)
        return True
