import logging
from collections import defaultdict
from typing import Protocol, cast, runtime_checkable

from ananta.interfaces.state_management_interface import StateManagementInterface
from ananta.services.database_operations import (
    BootstrapDatabaseStorage,
    DatabaseOperationService,
    PluginDatabaseStorage,
)
from ananta.services.key_value_operations import (
    BootstrapKeyValueStorage,
    KeyValueOperationService,
    KeyValueValidator,
    PluginKeyValueStorage,
)
from ananta.services.schema_management import (
    BootstrapSchemaStorage,
    NamespaceValidator,
    PluginSchemaStorage,
    SchemaManagementService,
)
from ananta.types.schema_standardizer import (
    SchemaStandardizer,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class PluginManagerProtocol(Protocol):
    def execute_action(
        self,
        plugin_name: str,
        params: dict[str, object],
        state: dict[str, object],
        APP_HOME: str,
        plugin_config: dict[str, object],
    ) -> dict[str, object]: ...

    def get_plugin(self, plugin_name: str) -> object: ...


def init_bootstrap(
    memory_data: defaultdict[str, defaultdict[str, list[object]]],
    schema_standardizer: SchemaStandardizer,
) -> tuple[SchemaManagementService, DatabaseOperationService, KeyValueOperationService]:
    schemas: dict[str, dict[str, object]] = {}
    runtime_values: dict[str, object] = {}

    # Initialize SchemaManagementService with bootstrap storage strategy
    bootstrap_storage = BootstrapSchemaStorage(schemas)
    schema_management_service = SchemaManagementService(
        storage_strategy=bootstrap_storage,
        namespace_validator=NamespaceValidator(),
        schema_standardizer=schema_standardizer,
    )

    # Initialize DatabaseOperationService with bootstrap storage strategy
    bootstrap_db_storage = BootstrapDatabaseStorage(memory_data)
    database_operation_service = DatabaseOperationService(
        storage_strategy=bootstrap_db_storage,
        namespace_validator=NamespaceValidator(),
    )

    # Initialize KeyValueOperationService with bootstrap storage strategy
    bootstrap_kv_storage = BootstrapKeyValueStorage(runtime_values)  # type: ignore[arg-type]
    # SAFE: runtime_values dict has correct StoredValue structure at runtime, explicit cast adds overhead
    key_value_operation_service = KeyValueOperationService(
        storage_strategy=bootstrap_kv_storage,
        validator=KeyValueValidator(),
    )

    logger.debug("StateService initialized in bootstrap mode with in-memory storage")
    logger.debug("SchemaManagementService configured with bootstrap storage strategy")
    logger.debug("DatabaseOperationService configured with bootstrap storage strategy")
    logger.debug("KeyValueOperationService configured with bootstrap storage strategy")
    return schema_management_service, database_operation_service, key_value_operation_service


def init_plugin(
    plugin_manager: object | None,
    plugin_name: str | None,
    schema_standardizer: SchemaStandardizer,
) -> tuple[SchemaManagementService, DatabaseOperationService, KeyValueOperationService, StateManagementInterface]:
    # Get state management plugin instance from plugin manager
    if plugin_manager is None:
        raise RuntimeError("Cannot initialize StateService in plugin mode without PluginManager")

    plugin_manager = cast(PluginManagerProtocol, plugin_manager)
    if plugin_name is None:
        raise RuntimeError("State plugin name not configured")
    state_plugin = cast(StateManagementInterface, plugin_manager.get_plugin(plugin_name))

    logger.debug(f"StateService got plugin instance: {plugin_name}")

    # CRITICAL: Notify plugin it's an active interface provider
    setter = getattr(state_plugin, "set_as_active_provider", None)
    if callable(setter):
        setter("StateManagementInterface")
        logger.debug(f"Notified {plugin_name} that it's active StateManagementInterface provider")

    # Initialize SchemaManagementService with plugin storage strategy
    plugin_storage = PluginSchemaStorage(state_plugin)
    schema_management_service = SchemaManagementService(
        storage_strategy=plugin_storage,
        namespace_validator=NamespaceValidator(),
        schema_standardizer=schema_standardizer,
    )

    # Initialize DatabaseOperationService with plugin storage strategy
    plugin_db_storage = PluginDatabaseStorage(state_plugin)
    database_operation_service = DatabaseOperationService(
        storage_strategy=plugin_db_storage,
        namespace_validator=NamespaceValidator(),
    )

    # Initialize KeyValueOperationService with plugin storage strategy
    plugin_kv_storage = PluginKeyValueStorage(state_plugin)
    key_value_operation_service = KeyValueOperationService(
        storage_strategy=plugin_kv_storage,
        validator=KeyValueValidator(),
    )

    logger.debug("StateService initialized in plugin mode (plugin validation deferred until first use)")
    logger.debug("SchemaManagementService configured with plugin storage strategy")
    logger.debug("DatabaseOperationService configured with plugin storage strategy")
    logger.debug("KeyValueOperationService configured with plugin storage strategy")
    return schema_management_service, database_operation_service, key_value_operation_service, state_plugin
