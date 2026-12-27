"""Pipeline specifications: authored, checked, stored in blob storage and loaded."""

from __future__ import annotations

import json
import re
from typing import Any

from ananta.error_handling import FrameworkError

from .artifact_storage import ArtifactStorage
from .constants import ErrorCode
from .pipeline_resolver import (
    check_json_schema_value,
    collect_layer_config_sources,
    collect_parameter_group_sources,
    validate_pipeline_spec_raw_and_loaded,
)
from .platform_access import PlatformAccess
from .platform_adapters import extract_arg_properties
from .schema import NAMESPACE

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _decode_blob_content(
    raw_content: object,
    spec_id: str,
    blob_id: str,
) -> str:
    """Decode blob retrieve_blob ``content`` field into a UTF-8 string.

    The blob storage filesystem provider returns ``content`` as a
    **hex-encoded string** (one ASCII pair per byte). Bootstrap mode
    returns raw bytes. Both shapes need to land as a decoded UTF-8
    string before JSON parsing.
    """
    if isinstance(raw_content, bytes):
        return raw_content.decode("utf-8")
    if isinstance(raw_content, str):
        if raw_content and _HEX_RE.match(raw_content):
            try:
                return bytes.fromhex(raw_content).decode("utf-8")
            except ValueError as exc:
                raise FrameworkError(
                    message=(f"Pipeline Spec {spec_id!r}: blob {blob_id} hex-decoding failed: {exc}"),
                    error_code=ErrorCode.INTERNAL_ERROR,
                ) from exc
        if raw_content.strip():
            return raw_content
    raise FrameworkError(
        message=(f"Pipeline Spec {spec_id!r}: blob {blob_id} returned empty or invalid content"),
        error_code=ErrorCode.INTERNAL_ERROR,
    )


def _parse_pipeline_spec_response(
    content: str,
    spec_id: str,
) -> dict[str, Any]:
    """Parse a Pipeline Spec model response as a JSON object.

    The thinking model is instructed to emit raw JSON — no markdown,
    no code fences, no headers. This parser strips leading/trailing
    whitespace and parses with the strict JSON parser. The model
    sometimes wraps with a stray code fence; we strip a single
    leading/trailing fence as a tolerance, but reject anything else.
    """
    if not content:
        raise FrameworkError(
            message=f"Pipeline Spec {spec_id!r} content is empty",
            error_code=ErrorCode.PARAMETER_ERROR,
        )
    body = content.strip()
    if body.startswith("```"):
        first_newline = body.find("\n")
        if first_newline != -1:
            body = body[first_newline + 1 :]
        if body.endswith("```"):
            body = body[:-3].rstrip()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise FrameworkError(
            message=(f"Pipeline Spec {spec_id!r} JSON failed to parse: {exc}"),
            error_code=ErrorCode.PARAMETER_ERROR,
        ) from exc
    if not isinstance(parsed, dict):
        raise FrameworkError(
            message=(f"Pipeline Spec {spec_id!r} JSON must be an object, got {type(parsed).__name__}"),
            error_code=ErrorCode.PARAMETER_ERROR,
        )
    return parsed


class PipelineSpecs:
    """Authored artifacts, with Pipeline Specs going to blob storage."""

    def __init__(self, *, platform: PlatformAccess, storage: ArtifactStorage, state_service: Any) -> None:
        self._platform = platform
        self._storage = storage
        self._state_service = state_service
        self.logger = platform.logger

    def create_authored_artifact(
        self,
        artifact_type: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Persist an authored-by-value artifact document.

        ``artifact_id`` and ``parent_id`` are derived deterministically
        from the focused Work Manifest (or, for ``brief``, from the
        authored document itself). The caller never authors identifiers.

        ``pipeline_spec`` is structured-data and bypasses the markdown
        artifact pipeline — it routes to ``_create_pipeline_spec`` and
        is persisted to blob storage.
        """
        authoring = self._storage.artifact_authoring_service(session_id)
        if artifact_type == "pipeline_spec":
            spec_id, manifest_id = authoring.derive_authored_ids(
                artifact_type,
                content,
            )
            return self._create_pipeline_spec(
                spec_id,
                manifest_id,
                content,
                session_id=session_id,
            )
        return authoring.create_authored_artifact(
            artifact_type,
            content,
        )

    def _create_pipeline_spec(
        self,
        spec_id: str,
        manifest_id: str,
        content: str,
        *,
        session_id: str,
    ) -> dict[str, Any]:
        """Persist an authored Pipeline Spec — JSON payload, blob storage."""
        content = self._storage.artifact_authoring_service(
            session_id,
        ).invoke_pipeline_spec_authoring(
            spec_id,
            manifest_id,
            content,
        )
        spec_dict = _parse_pipeline_spec_response(content, spec_id)
        style_family = str(
            spec_dict.get("piece", {}).get("style_family", ""),
        )
        if style_family:
            try:
                schema = self.load_pipeline_schema(style_family)
                self._validate_pipeline_spec_shapes(spec_dict, schema, spec_id)
                validate_pipeline_spec_raw_and_loaded(spec_dict, schema)
            except FrameworkError:
                raise
            except Exception as exc:
                raise FrameworkError(
                    message=f"PipelineSpec {spec_id!r} validation error: {exc}",
                    error_code=ErrorCode.PARAMETER_ERROR,
                ) from exc
        blob_namespace = "pipeline_specs"
        blob_metadata = {
            "filename": f"{spec_id}.json",
            "spec_id": spec_id,
            "manifest_id": manifest_id,
            "artifact_type": "pipeline_spec",
        }
        blob_service = self._platform.require_blob_storage_service()
        store_result = blob_service.store_blob(
            namespace=blob_namespace,
            content=json.dumps(spec_dict, indent=2).encode("utf-8"),
            metadata=blob_metadata,
        )
        blob_id = str(store_result.get("data", {}).get("blob_id", ""))
        if not blob_id:
            raise FrameworkError(
                message=f"Pipeline Spec {spec_id!r}: blob storage returned no blob_id",
                error_code=ErrorCode.INTERNAL_ERROR,
            )
        self._state_service.upsert_state(
            namespace=NAMESPACE,
            data={
                "table": "thinking_pipeline_spec",
                "record": {
                    "id": spec_id,
                    "manifest_id": manifest_id,
                    "status": "active",
                    "blob_id": blob_id,
                    "blob_namespace": blob_namespace,
                },
                "conflict_columns": ["id"],
            },
        )
        self.logger.info(
            "Pipeline Spec %s stored as blob %s (namespace %s, %d bytes)",
            spec_id,
            blob_id,
            blob_namespace,
            len(json.dumps(spec_dict)),
        )
        return {
            "artifact_type": "pipeline_spec",
            "artifact_id": spec_id,
            "parent_id": manifest_id,
            "status": "created",
            "content": json.dumps(spec_dict, indent=2),
            "knowledge_base_path": "",
            "source_memory_id": "",
            "blob_id": blob_id,
            "blob_namespace": blob_namespace,
        }

    @staticmethod
    def _build_lc_map(raw_lc: Any) -> dict[str, dict[str, Any]]:
        """Build layer_type → properties dict from raw layer_configs."""
        lc_map: dict[str, dict[str, Any]] = {}
        if isinstance(raw_lc, list):
            for lc in raw_lc:
                if isinstance(lc, dict):
                    lc_map[str(lc.get("layer_type", ""))] = dict(lc.get("properties", {}))
        elif isinstance(raw_lc, dict):
            for lt, props in raw_lc.items():
                lc_map[str(lt)] = dict(props) if isinstance(props, dict) else {}
        return lc_map

    @staticmethod
    def _build_pg_map(raw_pg: Any) -> dict[str, Any]:
        """Build param_key → value dict from raw parameter_groups."""
        pg_map: dict[str, Any] = {}
        if isinstance(raw_pg, list):
            for pg in raw_pg:
                if isinstance(pg, dict):
                    for k, v in pg.get("properties", {}).items():
                        pg_map[str(k)] = v
        elif isinstance(raw_pg, dict):
            for _, props in raw_pg.items():
                if isinstance(props, dict):
                    for k, v in props.items():
                        pg_map[str(k)] = v
        return pg_map

    def _validate_layer_config_shapes(
        self,
        discovery: Any,
        lc_map: dict[str, dict[str, Any]],
        schema: dict[str, Any],
    ) -> list[str]:
        """Validate layer_config values; return a list of error strings."""
        errors: list[str] = []
        seen: set[tuple[str, str, str, str]] = set()
        for layer_type, process, arg_key, lc_key in collect_layer_config_sources(schema):
            triple = (layer_type, process, arg_key, lc_key)
            if triple in seen or lc_key not in lc_map.get(layer_type, {}):
                seen.add(triple)
                continue
            seen.add(triple)
            value = lc_map[layer_type][lc_key]
            try:
                process_data = discovery.get_process_by_key(process)
            except Exception:
                continue
            extracted = extract_arg_properties(process_data) if isinstance(process_data, dict) else None
            if extracted is None:
                continue
            arg_schema = extracted[0].get(arg_key)
            if not isinstance(arg_schema, dict):
                continue
            path = f"layer_configs[{layer_type!r}].{lc_key} (→ {process}:{arg_key})"
            err = check_json_schema_value(value, arg_schema, path)
            if err:
                errors.append(err)
        return errors

    def _validate_parameter_group_shapes(
        self,
        discovery: Any,
        pg_map: dict[str, Any],
        schema: dict[str, Any],
    ) -> list[str]:
        """Validate parameter_group values; return a list of error strings."""
        errors: list[str] = []
        seen: set[tuple[str, str, str, str]] = set()
        for layer_type, process, arg_key, pg_key in collect_parameter_group_sources(schema):
            triple = (layer_type, process, arg_key, pg_key)
            if triple in seen or pg_key not in pg_map:
                seen.add(triple)
                continue
            seen.add(triple)
            value = pg_map[pg_key]
            try:
                process_data = discovery.get_process_by_key(process)
            except Exception:
                continue
            extracted = extract_arg_properties(process_data) if isinstance(process_data, dict) else None
            if extracted is None:
                continue
            arg_schema = extracted[0].get(arg_key)
            if not isinstance(arg_schema, dict):
                continue
            path = f"parameter_groups[{pg_key!r}] (→ {process}:{arg_key})"
            err = check_json_schema_value(value, arg_schema, path)
            if err:
                errors.append(err)
        return errors

    def _validate_one_modulation_assignment(
        self,
        discovery: Any,
        ma: dict[str, Any],
    ) -> list[str]:
        """Validate one modulation_assignment entry; return error strings."""
        ma_process = str(ma.get("process", ""))
        ma_params = ma.get("params", {})
        if not isinstance(ma_params, dict) or not ma_process:
            return []
        try:
            process_data = discovery.get_process_by_key(ma_process)
        except Exception:
            return []
        extracted = extract_arg_properties(process_data) if isinstance(process_data, dict) else None
        if extracted is None:
            return []
        ma_section = str(ma.get("section_name", "?"))
        ma_layer = str(ma.get("layer_type", "?"))
        errors: list[str] = []
        for param_name, value in ma_params.items():
            arg_schema = extracted[0].get(param_name)
            if not isinstance(arg_schema, dict):
                continue
            path = f"modulation_assignments[{ma_section!r}/{ma_layer!r}].{param_name} (→ {ma_process}:{param_name})"
            err = check_json_schema_value(value, arg_schema, path)
            if err:
                errors.append(err)
        return errors

    def _validate_modulation_assignment_shapes(
        self,
        discovery: Any,
        raw_ma: list[Any],
    ) -> list[str]:
        """Validate modulation_assignment params; return a list of error strings."""
        errors: list[str] = []
        for ma in raw_ma:
            if isinstance(ma, dict):
                errors.extend(self._validate_one_modulation_assignment(discovery, ma))
        return errors

    def _validate_pipeline_spec_shapes(
        self,
        spec_dict: dict[str, Any],
        schema: dict[str, Any],
        spec_id: str,
    ) -> None:
        """Validate layer_config, parameter_group, and modulation_assignment shapes.

        Raises ``FrameworkError`` listing all shape mismatches. Skips
        silently when the discovery service is unavailable.
        """
        try:
            discovery = self._platform.get_discovery_service()
        except FrameworkError:
            return

        lc_map = self._build_lc_map(spec_dict.get("layer_configs", []))
        pg_map = self._build_pg_map(spec_dict.get("parameter_groups", []))
        raw_ma = spec_dict.get("modulation_assignments", [])
        errors = self._validate_layer_config_shapes(discovery, lc_map, schema) + self._validate_parameter_group_shapes(discovery, pg_map, schema) + (self._validate_modulation_assignment_shapes(discovery, raw_ma) if isinstance(raw_ma, list) else [])
        if errors:
            bullet_list = "\n".join(f"  - {e}" for e in errors)
            raise FrameworkError(
                message=(f"PipelineSpec {spec_id!r} failed shape validation ({len(errors)} error(s)):\n{bullet_list}"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )

    def resolve_pipeline_spec_argument(
        self,
        pipeline_spec_id: str | None,
        pipeline_spec: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Resolve pipeline_spec_id or pipeline_spec into a dict."""
        if pipeline_spec is not None and pipeline_spec_id:
            raise FrameworkError(
                message=("Provide either pipeline_spec_id or pipeline_spec, not both"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        if pipeline_spec is not None:
            return pipeline_spec
        if pipeline_spec_id:
            return self._load_pipeline_spec_artifact(pipeline_spec_id)
        raise FrameworkError(
            message=("Either pipeline_spec_id or pipeline_spec is required"),
            error_code=ErrorCode.PARAMETER_ERROR,
        )

    def _load_pipeline_spec_artifact(self, spec_id: str) -> dict[str, Any]:
        """Load a Pipeline Spec artifact from blob storage by ID."""
        result = self._state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "thinking_pipeline_spec",
                "filters": {"id": spec_id, "is_deleted": 0},
            },
        )
        records = result.get("data", {}).get("records") or []
        if not records:
            raise FrameworkError(
                message=f"Pipeline Spec {spec_id!r} not found",
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        record = records[0]
        blob_id = str(record.get("blob_id", ""))
        if not blob_id:
            raise FrameworkError(
                message=(f"Pipeline Spec {spec_id!r} has no blob_id in its state record"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        blob_service = self._platform.require_blob_storage_service()
        blob_result = blob_service.retrieve_blob(blob_id)
        raw_content = blob_result.get("data", {}).get("content")
        content = _decode_blob_content(raw_content, spec_id, blob_id)
        return _parse_pipeline_spec_response(content, spec_id)

    def load_pipeline_spec_by_manifest(self, manifest_id: str) -> dict[str, Any]:
        """Load the most recent active Pipeline Spec for a given manifest."""
        result = self._state_service.read_state(
            namespace=NAMESPACE,
            query={
                "table": "thinking_pipeline_spec",
                "filters": {"manifest_id": manifest_id, "is_deleted": 0},
            },
        )
        records = result.get("data", {}).get("records") or []
        if not records:
            raise FrameworkError(
                message=(f"No Pipeline Spec found for manifest {manifest_id!r}"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        record = records[-1]
        spec_id = str(record.get("id", ""))
        blob_id = str(record.get("blob_id", ""))
        if not blob_id:
            raise FrameworkError(
                message=(f"Pipeline Spec {spec_id!r} for manifest {manifest_id!r} has no blob_id"),
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        blob_service = self._platform.require_blob_storage_service()
        blob_result = blob_service.retrieve_blob(blob_id)
        raw_content = blob_result.get("data", {}).get("content")
        content = _decode_blob_content(raw_content, spec_id, blob_id)
        return _parse_pipeline_spec_response(content, spec_id)

    def load_pipeline_schema(self, style_family: str) -> dict[str, Any]:
        """Load the pipeline schema JSON for a style family."""
        if not style_family:
            raise FrameworkError(
                message="style_family is required to load pipeline schema",
                error_code=ErrorCode.PARAMETER_ERROR,
            )
        kb_roots = self._platform.get_knowledge_base_roots()
        for kb_name, kb_root in kb_roots:
            if kb_name != style_family:
                continue
            schema_path = kb_root / "03_templates" / "pipeline_schema.json"
            if not schema_path.is_file():
                raise FrameworkError(
                    message=(f"pipeline_schema.json not found at {schema_path} for style_family {style_family!r}"),
                    error_code=ErrorCode.PARAMETER_ERROR,
                )
            schema: dict[str, Any] = json.loads(schema_path.read_text())
            return schema
        raise FrameworkError(
            message=(f"Knowledge base {style_family!r} not found — cannot load pipeline schema"),
            error_code=ErrorCode.PARAMETER_ERROR,
        )
