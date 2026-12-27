"""Text of the memory and identity items of a prompt."""

from __future__ import annotations

import json
from typing import Any

# Section headers for context in user messages (avoid magic strings)
APPENDIX_RELEVANT_CONTEXT_TITLE = "Relevant Context"


def format_memories(
    memories: list[dict[str, Any]],
    section_title: str,
) -> str:
    """Format memory items as context content.

    Uses bullet-point format for clean, scannable output.
    Memories are sorted by content for deterministic ordering (cache-friendly).

    Args:
        memories: List of memory dicts
        section_title: Title for this memory section

    Returns:
        Formatted string for system message
    """
    lines: list[str] = [f"{section_title}:"]

    # Sort memories by content for deterministic ordering (preserves LLM cache)
    def get_sort_key(mem: dict[str, Any]) -> str:
        if "content" in mem:
            content = mem["content"]
            return str(content) if content else ""
        if "text" in mem:
            return str(mem["text"])
        return ""

    sorted_memories = sorted(memories, key=get_sort_key)

    for mem in sorted_memories:
        # Handle different memory formats
        if "content" in mem:
            content = mem["content"]
            if isinstance(content, str) and content:
                lines.append(f"- {content}")
            elif content:
                lines.append(f"- {json.dumps(content)}")
        elif "text" in mem:
            text = str(mem["text"])
            if text:
                lines.append(f"- {text}")
        elif "source" in mem:
            # Skip meta-only entries
            continue
        else:
            # Fallback: serialize the whole memory
            lines.append(f"- {json.dumps(mem)}")

    return "\n".join(lines)


def format_identity(memories: list[dict[str, Any]]) -> str:
    """Format identity memories as plain content without section headers.

    Identity is unique to each Solet and should appear as natural
    first-person statements, not as bullet-point context.

    Args:
        memories: List of identity memory dicts

    Returns:
        Concatenated identity content
    """
    contents: list[str] = []

    for mem in memories:
        if "content" in mem:
            content = mem["content"]
            if isinstance(content, str) and content:
                contents.append(content)
            elif content:
                contents.append(json.dumps(content))
        elif "text" in mem:
            text = str(mem["text"])
            if text:
                contents.append(text)

    return " ".join(contents)
