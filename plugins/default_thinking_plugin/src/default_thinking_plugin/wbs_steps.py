"""The numbered steps of one Work Breakdown Structure document."""

from __future__ import annotations

import json
from typing import Any

from ananta.core.result_processing import ResultProcessorKind

from .pipeline_resolver import _apply_audibility_caps, _process_short_name
from .pipeline_spec import Segment

ProcessIOMap = dict[str, tuple[str | None, str, bool]]


class WbsStepWriter:
    """Owns the lines of one document and its running step number."""

    def __init__(self, *, schema: dict[str, Any], process_io_map: ProcessIOMap) -> None:
        self.schema = schema
        self.process_io_map: ProcessIOMap = process_io_map
        self.lines: list[str] = []
        self.step = 1

    def emit_full_step(
        self,
        header: str,
        title_phrase: str,
        process_key: str,
        params: dict[str, Any],
    ) -> None:
        self.lines.append(header)
        self.lines.append("")
        self.lines.append(f"[ ] {self.step}. {title_phrase}")
        self.lines.append(
            f"    RESULT_PROCESSOR_KIND: {ResultProcessorKind.INFERENCE.value}",
        )
        self.lines.append(
            f"    a) {title_phrase} ({process_key})",
        )
        self.lines.append("        Arguments:")
        self.lines.append(
            "        " + json.dumps(params, separators=(",", ":")),
        )
        self.lines.append("")
        self.step += 1

    def emit_simple_step(
        self,
        header: str,
        title_phrase: str,
        process_key: str,
        arguments: dict[str, Any] | None,
    ) -> None:
        self.lines.append(header)
        self.lines.append("")
        self.lines.append(f"[ ] {self.step}. {title_phrase}")
        self.lines.append(
            f"    RESULT_PROCESSOR_KIND: {ResultProcessorKind.INFERENCE.value}",
        )
        self.lines.append(f"    a) {title_phrase} ({process_key})")
        if arguments is not None:
            self.lines.append("        Arguments:")
            self.lines.append(
                "        " + json.dumps(arguments, separators=(",", ":")),
            )
        self.lines.append("")
        self.step += 1

    def get_io_keys(
        self,
        process_key: str,
    ) -> tuple[str | None, str, bool]:
        """Return (input_key, output_key, emit_format_arg) for a process.

        Falls back to audio I/O when the process is not in the map.
        """
        entry = self.process_io_map.get(process_key)
        if entry is not None:
            return entry
        return "input_audio_file", "output_audio_file", True

    def emit_post_processing_step(
        self,
        section: Segment,
        layer_type: str,
        current_input: str,
        process_key: str,
        params: dict[str, Any],
    ) -> str:
        short = _process_short_name(process_key)
        output_filename = f"{current_input}_{short}"
        capped = _apply_audibility_caps(
            process_key,
            layer_type,
            params,
            self.schema,
        )
        full_params = dict(capped)
        in_key, out_key, emit_format = self.get_io_keys(process_key)
        if in_key:
            full_params[in_key] = current_input
        full_params[out_key] = output_filename
        if emit_format:
            full_params.setdefault("output_audio_format", "wav")
        title_phrase = f"Apply {short.replace('_', ' ')} to the {section.name} {layer_type}"
        header = f"#### {short.replace('_', ' ').title()} ({layer_type})"
        self.emit_full_step(header, title_phrase, process_key, full_params)
        return output_filename
