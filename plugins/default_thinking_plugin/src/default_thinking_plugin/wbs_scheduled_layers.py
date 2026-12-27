"""The layers of a section that are scheduled in time windows."""

from __future__ import annotations

from typing import Any

from ananta.error_handling import FrameworkError

from .constants import ErrorCode
from .pipeline_resolver import _build_arc_lookup, _resolve_param_dict
from .pipeline_spec import (
    LayerConfig,
    ParameterGroup,
    PipelineSpec,
    ResolvedScheduledLayer,
    ScheduledWindow,
    Segment,
)
from .wbs_steps import WbsStepWriter


class ScheduledLayers:
    """Emits one source chain per window and joins them into a section stem."""

    def __init__(self, *, writer: WbsStepWriter, spec: PipelineSpec, schema: dict[str, Any]) -> None:
        self._writer = writer
        self.schema = schema
        # Lookup tables for per-window source resolution at emission time.
        self._pg_by_label: dict[str, ParameterGroup] = {pg.label: pg for pg in spec.parameter_groups}
        self._layer_config_by_type: dict[str, LayerConfig] = {lc.layer_type: lc for lc in spec.layer_configs}
        self._section_arcs_by_name: dict[str, dict[str, Any]] = _build_arc_lookup(spec.arcs)

    def emit_scheduled_layer(
        self,
        section: Segment,
        scheduled: ResolvedScheduledLayer,
        layer_outputs: dict[str, str],
    ) -> None:
        """Emit one source chain per window then join into a section stem.

        The join operation is read from the layer_def's
        ``scheduling_join`` field. Two joins are supported:

        - ``amix-with-offset`` (default): each window is delayed via
          ``ffmpeg_adelay`` to its ``t_start_s`` and all delayed
          files are mixed with ``ffmpeg_amix``. Used for
          ``event_schedule`` (motif fragments at scheduled times).
        - ``acrossfade``: consecutive window outputs are joined with
          ``ffmpeg_acrossfade`` at their boundary. Used for
          ``parameter_group_sequence`` (in-section harmonic motion).

        The final stem filename is published into ``layer_outputs``
        keyed by layer_type so the existing section-level mix picks
        it up uniformly with section-spanning layers.
        """
        if not scheduled.windows:
            return
        layer_def = self.schema.get("layer_types", {}).get(
            scheduled.layer_type,
        )
        if not isinstance(layer_def, dict):
            raise FrameworkError(
                message=(f"scheduled layer {scheduled.layer_type!r} is not declared in schema.layer_types"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        join = str(layer_def.get("scheduling_join", "amix-with-offset"))
        chain_outputs: list[tuple[ScheduledWindow, str]] = []
        for window in scheduled.windows:
            chain_output = self._emit_window_chain(
                section,
                scheduled.layer_type,
                layer_def,
                window,
            )
            chain_outputs.append((window, chain_output))
        section_stem = self._join_window_outputs(
            section,
            scheduled.layer_type,
            join,
            chain_outputs,
        )
        layer_outputs[scheduled.layer_type] = section_stem

    def _join_window_outputs(
        self,
        section: Segment,
        layer_type: str,
        join: str,
        chain_outputs: list[tuple[ScheduledWindow, str]],
    ) -> str:
        if join == "amix-with-offset":
            return self._join_amix_with_offset(
                section,
                layer_type,
                chain_outputs,
            )
        if join == "acrossfade":
            return self._join_acrossfade(
                section,
                layer_type,
                chain_outputs,
            )
        raise FrameworkError(
            message=(f"layer {layer_type!r} declares unsupported scheduling_join {join!r}; expected one of 'amix-with-offset', 'acrossfade'"),
            error_code=ErrorCode.PARAMETER_ERROR,
        )

    def _join_amix_with_offset(
        self,
        section: Segment,
        layer_type: str,
        chain_outputs: list[tuple[ScheduledWindow, str]],
    ) -> str:
        delayed_files: list[str] = []
        for window, chain_output in chain_outputs:
            delayed = self._emit_window_adelay(
                layer_type,
                window,
                chain_output,
            )
            delayed_files.append(delayed)
        return self._emit_window_amix(
            section,
            layer_type,
            delayed_files,
        )

    def _join_acrossfade(
        self,
        section: Segment,
        layer_type: str,
        chain_outputs: list[tuple[ScheduledWindow, str]],
    ) -> str:
        process_key = "plugin::audio_processing_plugin::ffmpeg_acrossfade"
        if not chain_outputs:
            raise FrameworkError(
                message=(f"layer {layer_type!r} acrossfade join called with no chain outputs"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        if len(chain_outputs) == 1:
            return chain_outputs[0][1]
        current = chain_outputs[0][1]
        for index, (window, next_output) in enumerate(chain_outputs[1:], start=1):
            crossfade_s = float(window.overrides.get("crossfade_s", 8.0))
            output_filename = f"{layer_type}_crossfade_{index}"
            params: dict[str, Any] = {
                "input_audio_files": [current, next_output],
                "output_audio_file": output_filename,
                "output_audio_format": "wav",
                "duration": crossfade_s,
            }
            title_phrase = f"Crossfade the {section.name} {layer_type} segment {index}"
            header = f"#### Crossfade {layer_type.title()} (segment {index})"
            self._writer.emit_full_step(
                header,
                title_phrase,
                process_key,
                params,
            )
            current = output_filename
        # Republish the final stem under the canonical name so the
        # finishing chain has a consistent reference (matches the
        # amix-with-offset branch).
        return current

    def _emit_window_chain(
        self,
        section: Segment,
        layer_type: str,
        layer_def: dict[str, Any],
        window: ScheduledWindow,
    ) -> str:
        """Emit primary process + post-processing for one window.

        Returns the filename of the last emitted step (the input the
        ``ffmpeg_adelay`` step then applies).
        """
        process_key = str(layer_def.get("process", ""))
        params = self._resolve_window_params(
            section,
            layer_type,
            layer_def.get("params", {}),
            window,
        )
        primary_filename = f"{layer_type}_event_{window.index}_t{int(window.t_start_s)}"
        full_params = dict(params)
        _, out_key, emit_format = self._writer.get_io_keys(process_key)
        full_params[out_key] = primary_filename
        if emit_format:
            full_params.setdefault("output_audio_format", "wav")
        title_phrase = f"Generate the {section.name} {layer_type} event at t={int(window.t_start_s)}s"
        header = f"#### Generate {layer_type.title()} (event {window.index})"
        self._writer.emit_full_step(header, title_phrase, process_key, full_params)
        current = primary_filename
        for step in layer_def.get("post_processing", []):
            if not isinstance(step, dict):
                continue
            step_process = str(step["process"])
            step_params = self._resolve_window_params(
                section,
                layer_type,
                step.get("params", {}),
                window,
            )
            current = self._writer.emit_post_processing_step(
                section,
                layer_type,
                current,
                step_process,
                step_params,
            )
        return current

    def _emit_window_adelay(
        self,
        layer_type: str,
        window: ScheduledWindow,
        input_filename: str,
    ) -> str:
        """Emit ``ffmpeg_adelay`` for one window. Returns the delayed filename."""
        delay_ms = int(window.t_start_s * 1000)
        process_key = "plugin::audio_processing_plugin::ffmpeg_adelay"
        output_filename = f"{input_filename}_delayed"
        params: dict[str, Any] = {
            "input_audio_file": input_filename,
            "output_audio_file": output_filename,
            "output_audio_format": "wav",
            "delays": f"{delay_ms}|{delay_ms}",
        }
        title_phrase = f"Delay the {layer_type} event {window.index} to t={int(window.t_start_s)}s"
        header = f"#### Delay {layer_type.title()} (event {window.index})"
        self._writer.emit_full_step(header, title_phrase, process_key, params)
        return output_filename

    def _emit_window_amix(
        self,
        section: Segment,
        layer_type: str,
        delayed_files: list[str],
    ) -> str:
        """Emit a single ``ffmpeg_amix`` joining all delayed window stems."""
        process_key = "plugin::audio_processing_plugin::ffmpeg_amix"
        output_filename = f"{layer_type}_section_stem"
        params: dict[str, Any] = {
            "input_audio_files": list(delayed_files),
            "output_audio_file": output_filename,
            "output_audio_format": "wav",
            "input_count": len(delayed_files),
        }
        title_phrase = f"Mix the {section.name} {layer_type} events into one stem"
        header = f"#### Mix {layer_type.title()} Events"
        self._writer.emit_full_step(header, title_phrase, process_key, params)
        return output_filename

    def _resolve_window_params(
        self,
        section: Segment,
        layer_type: str,
        params_spec: Any,
        window: ScheduledWindow,
    ) -> dict[str, Any]:
        """Resolve schema params with scheduled-window scope.

        Threads ``current_window=window`` so
        ``event_schedule_entry.<field>`` overrides resolve to the
        window's per-entry values when present, and fall through to
        the layer_config default otherwise.
        """
        if not isinstance(params_spec, dict):
            return {}
        pg_label = section.properties.get("parameter_group")
        parameter_group: ParameterGroup | None = None
        if isinstance(pg_label, str):
            parameter_group = self._pg_by_label.get(pg_label)
        layer_config = self._layer_config_by_type.get(layer_type)
        override = next(
            (ov for ov in section.layer_overrides if ov.layer_type == layer_type),
            None,
        )
        section_arcs = self._section_arcs_by_name.get(section.name, {})
        return _resolve_param_dict(
            params_spec,
            section,
            parameter_group,
            layer_config,
            override,
            section_arcs,
            self.schema,
            current_window=window,
        )
