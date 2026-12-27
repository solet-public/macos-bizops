"""The finishing chain that turns a section's layers into its stem."""

from __future__ import annotations

from typing import Any

from .pipeline_resolver import (
    _evaluate_condition,
    _per_layer_finishing_active,
    _resolve_param_dict,
    _section_stem_filename,
)
from .pipeline_spec import Segment
from .wbs_steps import WbsStepWriter


class FinishingChain:
    """Emits the finishing steps the schema declares for a section."""

    def __init__(self, *, writer: WbsStepWriter, schema: dict[str, Any], artifact_prefix: str, phase_number: int) -> None:
        self._writer = writer
        self.schema = schema
        self.artifact_prefix = artifact_prefix
        self.phase_number = phase_number

    def emit_finishing_chain(
        self,
        section: Segment,
        layer_outputs: dict[str, str],
    ) -> str:
        current = self._initial_finishing_input(layer_outputs)
        # The downstream phase reads the bare ``_section_stem.wav``
        # filename (no suffix). Identify the last finishing step that
        # actually runs for this section so its output can publish under
        # the bare name; intermediate steps keep their per-step suffix.
        chain_steps = self.schema.get("segment_finishing", [])
        active_publishing = [step for step in chain_steps if self._finishing_step_active(step, section) and not step.get("applies_to_each_layer")]
        last_publishing_id = id(active_publishing[-1]) if active_publishing else None
        for step_def in chain_steps:
            if not self._finishing_step_active(step_def, section):
                continue
            name = str(step_def.get("name", ""))
            if step_def.get("applies_to_each_layer") is True:
                self._emit_per_layer_finishing(
                    section,
                    step_def,
                    layer_outputs,
                )
                continue
            is_final = id(step_def) == last_publishing_id
            if name == "mix":
                current = self._emit_mix(
                    section,
                    layer_outputs,
                    is_final=is_final,
                )
                continue
            current = self._emit_finishing_step(
                section,
                step_def,
                current,
                is_final=is_final,
            )
        return current

    def _initial_finishing_input(
        self,
        layer_outputs: dict[str, str],
    ) -> str:
        """Seed the finishing chain when there is no mix step.

        If the schema declares a mix step, mix sets the chain's input.
        Otherwise the single active layer's last output is the stem.
        With multiple layers and no mix, raise — schemas with multi-
        layer sections must declare how layers combine.
        """
        has_mix = any(step.get("name") == "mix" for step in self.schema.get("segment_finishing", []))
        if has_mix:
            return ""
        if len(layer_outputs) == 1:
            return next(iter(layer_outputs.values()))
        if not layer_outputs:
            return ""
        raise ValueError(
            "Schema has multiple active layers but no mix step in segment_finishing. Add a mix step or restrict layers.",
        )

    def _finishing_step_active(
        self,
        step_def: dict[str, Any],
        section: Segment,
    ) -> bool:
        if step_def.get("required") is True:
            return True
        if step_def.get("applies_to_each_layer") is True:
            return True
        if step_def.get("name") == "mix":
            return True
        condition = step_def.get("active_when")
        if condition is None:
            return False
        return _evaluate_condition(condition, section, {})

    def _emit_mix(
        self,
        section: Segment,
        layer_outputs: dict[str, str],
        *,
        is_final: bool = False,
    ) -> str:
        process_key = self._mix_process_key()
        output_filename = _section_stem_filename(
            self.artifact_prefix,
            self.phase_number,
            section.name,
            "" if is_final else "raw",
        )
        input_files = list(layer_outputs.values())
        params = {
            "input_audio_files": input_files,
            "output_audio_file": output_filename,
            "output_audio_format": "wav",
            "input_count": len(input_files),
        }
        self._writer.emit_full_step(
            "#### Mix Layers",
            f"Mix the {section.name} layers into one raw section stem",
            process_key,
            params,
        )
        return output_filename

    def _mix_process_key(self) -> str:
        for step in self.schema.get("segment_finishing", []):
            if step.get("name") == "mix":
                return str(step["process"])
        raise ValueError("Schema segment_finishing has no 'mix' entry")

    def _emit_finishing_step(
        self,
        section: Segment,
        step_def: dict[str, Any],
        current_input: str,
        *,
        is_final: bool = False,
    ) -> str:
        name = str(step_def.get("name", ""))
        process_key = str(step_def["process"])
        suffix = "" if is_final else self._finishing_suffix(name)
        output_filename = _section_stem_filename(
            self.artifact_prefix,
            self.phase_number,
            section.name,
            suffix,
        )
        resolved = _resolve_param_dict(
            step_def.get("params", {}),
            section,
            None,
            None,
            None,
            {},
            self.schema,
        )
        params = dict(resolved)
        if current_input:
            params["input_audio_file"] = current_input
        params["output_audio_file"] = output_filename
        params.setdefault("output_audio_format", "wav")
        title_phrase = self._finishing_title_phrase(name, section.name)
        header = f"#### {name.title()}"
        self._writer.emit_full_step(header, title_phrase, process_key, params)
        return output_filename

    def _finishing_suffix(self, name: str) -> str:
        suffixes = {
            "envelope": "shaped",
            "widen": "wide",
            "reverb": "reverb",
            "normalize": "complete",
        }
        return suffixes.get(name, name)

    def _finishing_title_phrase(self, name: str, section_name: str) -> str:
        return f"Apply {name} to the {section_name} section stem"

    def _emit_per_layer_finishing(
        self,
        section: Segment,
        step_def: dict[str, Any],
        layer_outputs: dict[str, str],
    ) -> None:
        name = str(step_def.get("name", ""))
        process_key = str(step_def["process"])
        for layer in section.layers:
            override = next(
                (ov for ov in section.layer_overrides if ov.layer_type == layer.layer_type),
                None,
            )
            if not _per_layer_finishing_active(step_def, override):
                continue
            current_input = layer_outputs[layer.layer_type]
            output_filename = f"{current_input}_{name}"
            resolved = _resolve_param_dict(
                step_def.get("params", {}),
                section,
                None,
                None,
                override,
                {},
                self.schema,
            )
            params = dict(resolved)
            params["input_audio_file"] = current_input
            params["output_audio_file"] = output_filename
            params.setdefault("output_audio_format", "wav")
            self._writer.emit_full_step(
                f"#### {name.title()} ({layer.layer_type})",
                f"Apply {name} fade-in to the {section.name} {layer.layer_type}",
                process_key,
                params,
            )
            layer_outputs[layer.layer_type] = output_filename
