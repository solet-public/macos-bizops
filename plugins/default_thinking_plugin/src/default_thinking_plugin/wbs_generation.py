# pyright: reportUnusedFunction=false
"""WBS markdown generator extracted from ``pipeline_resolver``.

``generate_wbs`` walks the resolved ``PipelineSpec`` + pipeline schema
and emits the executable Work Breakdown Structure markdown document
the platform consumes for Phase 2 execution.  The internal
``_WBSBuilder`` class writes it, with ``wbs_steps``,
``wbs_scheduled_layers`` and ``wbs_finishing``.

The resolver-side helpers these modules consume (``_resolve_param_dict``,
``_build_arc_lookup``, ``_evaluate_condition``, ``_apply_audibility_caps``,
``_process_short_name``, ``_generation_filename``,
``_section_stem_filename``) remain in ``pipeline_resolver`` so they
only ever pull from there — never the other direction.
"""

from __future__ import annotations

from typing import Any

from .pipeline_resolver import _generation_filename
from .pipeline_spec import PipelineSpec, Segment, SegmentLayer
from .wbs_finishing import FinishingChain
from .wbs_scheduled_layers import ScheduledLayers
from .wbs_steps import ProcessIOMap, WbsStepWriter


def generate_wbs(
    spec: PipelineSpec,
    schema: dict[str, Any],
    *,
    wbs_id: str,
    manifest_id: str,
    phase_number: int,
    phase_name: str,
    artifact_prefix: str,
    process_io_map: ProcessIOMap | None = None,
) -> str:
    """Generate a complete WBS markdown string from a resolved spec."""
    builder = _WBSBuilder(
        spec=spec,
        schema=schema,
        wbs_id=wbs_id,
        manifest_id=manifest_id,
        phase_number=phase_number,
        phase_name=phase_name,
        artifact_prefix=artifact_prefix,
        process_io_map=process_io_map or {},
    )
    return builder.build()


class _WBSBuilder:
    """Internal builder that assembles a WBS markdown document."""

    def __init__(
        self,
        *,
        spec: PipelineSpec,
        schema: dict[str, Any],
        wbs_id: str,
        manifest_id: str,
        phase_number: int,
        phase_name: str,
        artifact_prefix: str,
        process_io_map: ProcessIOMap | None = None,
    ) -> None:
        self.spec = spec
        self.wbs_id = wbs_id
        self.manifest_id = manifest_id
        self.phase_number = phase_number
        self.phase_name = phase_name
        self.artifact_prefix = artifact_prefix
        self._writer = WbsStepWriter(schema=schema, process_io_map=process_io_map or {})
        self._scheduled = ScheduledLayers(writer=self._writer, spec=spec, schema=schema)
        self._finishing = FinishingChain(writer=self._writer, schema=schema, artifact_prefix=artifact_prefix, phase_number=phase_number)

    def build(self) -> str:
        self._emit_header()
        for section_index, section in enumerate(self.spec.sections, start=1):
            self._emit_section(section_index, section)
        self._emit_phase_completion()
        return "\n".join(self._writer.lines).rstrip() + "\n"

    # ── header / phase completion ──

    def _emit_header(self) -> None:
        self._writer.lines.extend(
            [
                "# Work Breakdown Structure",
                "",
                f"WBS ID: {self.wbs_id}",
                f"WORK_MANIFEST: {self.manifest_id}",
                "Status: ready",
                "",
                f"## Phase {self.phase_number}. {self.phase_name}",
                "",
            ]
        )

    def _emit_phase_completion(self) -> None:
        self._writer.lines.append(f"### Phase {self.phase_number} Completion")
        self._writer.lines.append("")
        self._writer.emit_simple_step(
            "#### Phase Completion Record",
            f"Record the completed Phase {self.phase_number} state",
            "service_interface::thinking_service::record_work_breakdown_structure_step_state",
            arguments={
                "wbs_id": self.wbs_id,
                "step_number": self._writer.step,
                "status": "completed",
            },
        )
        self._writer.emit_simple_step(
            "#### Phase Manifest Update",
            f"Record the completed Phase {self.phase_number} outcome in the Work Manifest",
            "service_interface::thinking_service::record_work_manifest_phase_state",
            arguments={
                "manifest_id": self.manifest_id,
                "phase_number": self.phase_number,
                "status": "completed",
                "outcome_summary": (f"Phase {self.phase_number} ({self.phase_name}) complete; all section stems and the phase artifacts produced."),
            },
        )

    # ── per-section ──

    def _emit_section(self, section_index: int, section: Segment) -> None:
        title = self._section_title(section_index, section)
        self._writer.lines.append(title)
        self._writer.lines.append("")
        layer_outputs: dict[str, str] = {}
        for layer in section.layers:
            self._emit_section_spanning_layer(section, layer, layer_outputs)
        for scheduled in section.scheduled_layers:
            self._scheduled.emit_scheduled_layer(section, scheduled, layer_outputs)
        finishing_output = self._finishing.emit_finishing_chain(section, layer_outputs)
        self._emit_record_state(section, finishing_output)

    def _section_title(self, section_index: int, section: Segment) -> str:
        movement_name = section.properties.get("movement_name") or section.name
        return f"### Work Item {self.phase_number}.{section_index}: Build the {movement_name} section"

    # ── layer emission ──

    def _emit_section_spanning_layer(
        self,
        section: Segment,
        layer: SegmentLayer,
        layer_outputs: dict[str, str],
    ) -> None:
        """Emit a section-spanning layer's full chain into the WBS."""
        if layer.source_type == "generate":
            current = self._emit_generation_step(section, layer)
        else:
            current = self._extract_reference_input(layer)
        layer_outputs[layer.layer_type] = current
        for process_key, params in layer.post_processing:
            current = self._writer.emit_post_processing_step(
                section,
                layer.layer_type,
                current,
                process_key,
                params,
            )
        layer_outputs[layer.layer_type] = current

    def _emit_generation_step(
        self,
        section: Segment,
        layer: SegmentLayer,
    ) -> str:
        output_filename = _generation_filename(
            self.artifact_prefix,
            self.phase_number,
            section.name,
            layer.layer_type,
        )
        params = dict(layer.params)
        _, out_key, emit_format = self._writer.get_io_keys(layer.process)
        params[out_key] = output_filename
        if emit_format:
            params.setdefault("output_audio_format", "wav")
        title_phrase = f"Generate the {section.name} {layer.layer_type}"
        header = f"#### Generate {layer.layer_type.title()}"
        self._writer.emit_full_step(header, title_phrase, layer.process, params)
        return output_filename

    def _extract_reference_input(self, layer: SegmentLayer) -> str:
        ref = layer.params.get("input_audio_file")
        if not ref:
            raise ValueError(
                f"Reference layer {layer.layer_type!r} requires 'input_audio_file' in params",
            )
        return str(ref)

    # ── record state ──

    def _emit_record_state(self, section: Segment, finishing_output: str) -> None:
        title = f"Record the {section.name} section stem filename and step state"
        if finishing_output:
            title = f"{title} ({finishing_output})"
        arguments: dict[str, Any] = {
            "wbs_id": self.wbs_id,
            "step_number": self._writer.step,
            "status": "completed",
        }
        if finishing_output:
            arguments["output_artifacts"] = [f"{finishing_output}.wav"]
        self._writer.emit_simple_step(
            "#### Record State",
            title,
            "service_interface::thinking_service::record_work_breakdown_structure_step_state",
            arguments=arguments,
        )
