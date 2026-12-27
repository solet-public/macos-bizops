"""Small classes that fit the platform to the plugin's other modules."""

from __future__ import annotations

from typing import Any

from ananta.error_handling import FrameworkError

from .platform_access import PlatformAccess


class PluginKnowledgeWriter:
    """Adapts the platform's knowledge base helpers to KnowledgeWriter."""

    def __init__(self, platform: PlatformAccess) -> None:
        self._platform = platform

    def write(self, path: str, content: str) -> None:
        self._platform.write_to_thinking_plans_kb(path, content)

    def read(self, path: str) -> str:
        return self._platform.read_from_thinking_plans_kb(path)


class PluginStateStore:
    """Adapts the platform's state service to StateStore."""

    def __init__(self, state_service: Any, namespace: str) -> None:
        self._state_service = state_service
        self._namespace = namespace

    def write_state(
        self,
        namespace: str,
        data: dict[str, object],
    ) -> Any:
        return self._state_service.write_state(namespace=namespace, data=data)

    def read_state(
        self,
        namespace: str,
        query: dict[str, object],
    ) -> dict[str, Any]:
        result = self._state_service.read_state(namespace=namespace, query=query)
        return result if isinstance(result, dict) else {}

    def update_state(
        self,
        namespace: str,
        query: dict[str, object],
        updates: dict[str, object],
    ) -> dict[str, Any]:
        result = self._state_service.update_state(
            namespace=namespace,
            query=query,
            updates=updates,
        )
        return result if isinstance(result, dict) else {}

    def generate_id(self, *, prefix: str) -> str:
        return str(self._state_service.fields.generate_id(prefix=prefix))


class PluginJosekiCardWriter:
    """Adapts the platform's authored-joseki KB write to JosekiCardWriter."""

    def __init__(self, platform: PlatformAccess) -> None:
        self._platform = platform

    def write(self, path: str, content: str) -> None:
        self._platform.write_to_authored_joseki_kb(path, content)


class PluginJosekiCardReader:
    """Adapts the platform's authored-joseki KB read to JosekiCardReader."""

    def __init__(self, platform: PlatformAccess) -> None:
        self._platform = platform

    def read(self, path: str) -> str:
        return self._platform.read_from_authored_joseki_kb(path)


class PluginPlanTemplateCardWriter:
    """Adapts the platform's plan_templates KB write to PlanTemplateCardWriter."""

    def __init__(self, platform: PlatformAccess) -> None:
        self._platform = platform

    def write(self, path: str, content: str) -> None:
        self._platform.write_to_plan_templates_kb(path, content)


class PluginPlanTemplateCardReader:
    """Adapts the platform's plan_templates KB read to PlanTemplateCardReader."""

    def __init__(self, platform: PlatformAccess) -> None:
        self._platform = platform

    def read(self, path: str) -> str:
        return self._platform.read_from_plan_templates_kb(path)


class PluginProcessSchemaLookup:
    """Adapts the platform's discovery service to ProcessSchemaLookup.

    Retrieves full argument property schemas (including ``minimum``,
    ``maximum``, ``enum`` constraints) for WBS argument validation.
    """

    def __init__(self, platform: PlatformAccess) -> None:
        self._platform = platform

    def get_arg_properties(
        self,
        process_key: str,
    ) -> dict[str, dict[str, object]]:
        try:
            discovery = self._platform.get_discovery_service()
        except FrameworkError:
            return {}
        process_data = discovery.get_process_by_key(process_key)
        if not isinstance(process_data, dict):
            return {}
        extracted = extract_arg_properties(process_data)
        if extracted is None:
            return {}
        arg_props, required_names = extracted
        # Fold the object-level "required" list into each property dict —
        # consumers (``_validate_wbs_arguments``, ``authored_validation``)
        # read per-property ``required``, which JSON schema keeps at the
        # object level. Without this fold the required-argument checks can
        # never fire (they read a key that is structurally absent). New
        # dicts, not mutations: the registry owns the originals.
        return {name: {**prop, "required": name in required_names} for name, prop in arg_props.items() if isinstance(prop, dict)}

    def key_exists(self, process_key: str) -> bool:
        """True when the key resolves in the LIVE process registry.

        Deliberately does NOT swallow a missing discovery service: an
        unknown-key verdict from a dead registry would be a false error,
        so unavailability propagates loudly instead (fail fast).
        """
        discovery = self._platform.get_discovery_service()
        return discovery.get_process_by_key(process_key) is not None


def extract_arg_properties(process_data: dict[str, Any]) -> tuple[dict[str, Any], set[str]] | None:
    invocation = process_data.get("invocation_schema", {})
    if not isinstance(invocation, dict):
        return None
    outer_props = invocation.get("properties", {})
    if not isinstance(outer_props, dict):
        return None
    args_schema = outer_props.get("arguments", {})
    if not isinstance(args_schema, dict):
        return None
    arg_props = args_schema.get("properties", {})
    if not isinstance(arg_props, dict):
        return None
    required_raw = args_schema.get("required", [])
    required_names: set[str] = set(required_raw) if isinstance(required_raw, list) else set()
    return arg_props, required_names
