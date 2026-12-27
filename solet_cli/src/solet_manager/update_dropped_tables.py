"""Disclose rows in tables retired by this release."""

from dataclasses import replace
from pathlib import Path
from typing import cast

from .errors import ManagerError
from .existing_install_adapters import ExistingInstallAdapterRegistry
from .models import CommandResult, InstanceInventoryRecordV2, JsonValue
from .update_runtime_plan import RuntimeSeams

RETIRED_TABLES = (("core", "work_folder_event"), ("core", "work_folder"), ("agent_messaging_plugin", "session_effect_grant"), ("agent_messaging_plugin", "managed_dispatch"), ("agent_messaging_plugin", "managed_dispatch_event"), ("agent_messaging_plugin", "lane_charter"))


def dropped_tables(seams: RuntimeSeams, record: InstanceInventoryRecordV2) -> list[dict[str, JsonValue]]:
    registry = ExistingInstallAdapterRegistry(record.name, Path(record.target.canonical_path), Path(record.service_identity.bridge_cli_path), None)
    rows: list[dict[str, JsonValue]] = []
    for namespace in dict.fromkeys(namespace for namespace, _ in RETIRED_TABLES):
        names = [table for ns, table in RETIRED_TABLES if ns == namespace]
        tables = _tables(seams, registry, namespace)
        for table in names:
            physical = f"{namespace}__{table}"
            if isinstance(tables, dict) and physical not in tables:
                continue
            count = _count(seams, registry, namespace, table) if isinstance(tables, dict) else None
            if count != 0:
                rows.append({"table": physical, "rows": count})
    return rows


def _tables(seams: RuntimeSeams, registry: ExistingInstallAdapterRegistry, namespace: str) -> JsonValue:
    try:
        return seams.invoke_bridge(registry, "service_interface::state_service::describe_schema", {"namespace": namespace}, "state.read", 30).get("tables")
    except ManagerError:
        return None


def _count(seams: RuntimeSeams, registry: ExistingInstallAdapterRegistry, namespace: str, table: str) -> int | None:
    try:
        answer = seams.invoke_bridge(registry, "service_interface::state_service::count", {"namespace": namespace, "data": {"table": table}}, "state.read", 30)
    except ManagerError:
        return None
    result = answer.get("result")
    value = result.get("value") if isinstance(result, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def disclose(result: CommandResult, rows: list[dict[str, JsonValue]], *, runtime_preview: bool = False) -> CommandResult:
    data = dict(result.data)
    data["dropped_tables"] = cast(list[JsonValue], rows)
    if runtime_preview and rows:
        preservation = cast(dict[str, JsonValue], data["preservation"])
        untouched = cast(list[JsonValue], preservation["non_touch_surfaces"])
        data["preservation"] = {**preservation, "non_touch_surfaces": [item for item in untouched if item not in {"postgresql_roles_databases_and_passwords", "memories_and_knowledge_state"}]}
    if not rows:
        return replace(result, data=data)
    return replace(result, message=result.message + "\n" + "\n".join(_disclosure_lines(rows)), data=data)


def _disclosure_lines(rows: list[dict[str, JsonValue]]) -> list[str]:
    lines: list[str] = []
    counted = [row for row in rows if row["rows"] is not None]
    unknown = [row for row in rows if row["rows"] is None]
    if counted:
        lines.append("This update drops database tables that hold data. The rows cannot be restored:")
        lines.extend(f"  {row['table']}: {row['rows']} rows" for row in counted)
    if unknown:
        lines.append("These tables could not be looked at because the solet did not answer. The update drops those that exist; their rows cannot be restored:")
        lines.extend(f"  {row['table']}: number of rows not known" for row in unknown)
    return lines
