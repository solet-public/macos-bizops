import logging
from collections import defaultdict
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import TypedDict, cast

from ananta.constants import DEFAULT_STATE_MANAGEMENT_PLUGIN as DEFAULT_STATE_MANAGEMENT_PLUGIN
from ananta.core.domain.enums import ErrorSeverity
from ananta.core.domain.types import ActionResult
from ananta.error_handling import FrameworkError
from ananta.interfaces.state_management_interface import StateManagementInterface, StateTransaction
from ananta.services.state_service.record_fields import (
    RecordFields,
)
from ananta.services.state_service.storage_backends import (
    PluginManagerProtocol,
    init_bootstrap,
    init_plugin,
)
from ananta.services.string_generation_operations import (
    StringGenerationService,
)
from ananta.types.schema_standardizer import (
    SchemaStandardizer,
)

logger = logging.getLogger(__name__)


# TypedDict definitions for complex data structures
class PluginActionConfig(TypedDict):
    database_name: str
    max_connections: int
    connection_timeout: int
    enable_wal_mode: bool
    enable_foreign_keys: bool
    log_level: str


class ActionParameters(TypedDict, total=False):
    action: dict[str, str]
    calling_service: str
    calling_namespace: str
    namespace: str
    schema: dict[str, object]
    query: dict[str, object]
    data: dict[str, object]
    filters: dict[str, object]
    sql: str
    job_id: str
    updates: dict[str, object]
    key: str
    value: object
    scope: str
    ttl: int | None


class BootstrapData(TypedDict):
    memory_data: dict[str, dict[str, list[object]]]
    schemas: dict[str, dict[str, object]]
    runtime_values: dict[str, object]


class AsyncJobData(TypedDict, total=False):
    job_id: str
    status: str
    result: dict[str, object] | None
    error: dict[str, object] | None
    created_at: str
    updated_at: str
    ttl: int | None


class KeyValueRecord(TypedDict):
    namespace: str
    key: str
    value: object
    scope: str
    ttl: int | None
    created_at: str
    updated_at: str


class GenerateStringResult(TypedDict):
    string: str
    actual_length: int


class ColumnDefinition(TypedDict, total=False):
    type: str
    primary_key: bool
    nullable: bool
    default: object
    unique: bool
    foreign_key: str
    auto_increment: bool


# Protocol interfaces for service dependencies
class StateService:
    def __init__(
        self,
        plugin_manager: PluginManagerProtocol | None = None,
        app_home: str = "",
        state_plugin_name: str | None = None,
    ) -> None:
        """
        Initialize StateService.

        Args:
            plugin_manager: Plugin manager instance (None for bootstrap mode)
            app_home: Application home directory
            state_plugin_name: Name of state management plugin to use (required in plugin mode)
                              If None in plugin mode, will fail fast with clear error.
        """
        self.app_home = app_home

        # ARCHITECTURE: Plugin name explicitly provided or from environment
        # Fail fast if plugin_manager exists but no plugin name available
        if plugin_manager is not None:
            if state_plugin_name is None:
                # Try environment variable set by launch script
                import os

                state_plugin_name = os.environ.get("ANANTA_STATE_PLUGIN")

            if state_plugin_name is None:
                raise ValueError("state_plugin_name must be provided when using plugin mode. Set ANANTA_STATE_PLUGIN environment variable or pass state_plugin_name parameter. The launch script should detect and set the correct plugin name.")

        # NO FALLBACK - fail fast if not provided
        # In bootstrap mode (plugin_manager=None), state_plugin_name can be None
        self._state_plugin_name = state_plugin_name
        self._schema_standardizer = SchemaStandardizer()  # Handle standard field creation
        self._plugin_validated = False  # Track if plugin validation has been done

        # State management plugin instance (initialized in plugin mode)
        self._state_plugin: StateManagementInterface | None = None

        # Initialize StringGenerationService (stateless service, initialized once)
        self.fields = RecordFields(StringGenerationService())

        # ARCHITECTURE: StateService operates in single-threaded action processing model
        # No locks needed - ActionQueuePoller processes actions sequentially

        self.plugin_manager = plugin_manager
        self.bootstrap_mode = plugin_manager is None

        if self.bootstrap_mode:
            logger.debug(f"{self.__class__.__name__} initializing in bootstrap mode")
            self.memory_data: defaultdict[str, defaultdict[str, list[object]]] = defaultdict(lambda: defaultdict(list))
            (
                self.schemas,
                self._database_operation_service,
                self.key_values,
            ) = init_bootstrap(self.memory_data, self._schema_standardizer)
        else:
            logger.debug(f"{self.__class__.__name__} initializing in plugin mode")
            (
                self.schemas,
                self._database_operation_service,
                self.key_values,
                self._state_plugin,
            ) = init_plugin(plugin_manager, self._state_plugin_name, self._schema_standardizer)

    def _validate_state_plugin(self) -> StateManagementInterface:
        """Validate that state plugin exists and is available.

        Returns:
            The state plugin typed as StateManagementInterface

        Raises:
            FrameworkError: If plugin not found or doesn't implement interface
        """
        if self._state_plugin is None:
            raise FrameworkError(
                message="State plugin not initialized",
                error_code="state_service.plugin_not_initialized",
                details={"plugin_name": self._state_plugin_name},
                severity=ErrorSeverity.ERROR,
            )

        return self._state_plugin

    def _ensure_ready(self) -> StateManagementInterface:
        """Ensure state plugin exists, implements interface, and is ready.

        Returns:
            The state plugin typed as StateManagementInterface

        Raises:
            FrameworkError: If plugin not found, doesn't implement interface, or not ready
        """
        plugin = self._validate_state_plugin()

        # READINESS CONTRACT: Verify plugin is ready before use
        if not plugin.is_ready():
            error = plugin.readiness_error or "Unknown readiness error"
            raise FrameworkError(f"State plugin '{self._state_plugin_name}' not ready: {error}")

        return plugin

    def _validate_namespace(self, namespace: str) -> None:
        if not namespace:
            raise FrameworkError(
                message="Namespace must be a non-empty string",
                error_code="state_service.invalid_namespace",
                details={"provided_namespace": namespace},
                severity=ErrorSeverity.ERROR,
            )

        if not namespace.replace("_", "").replace("-", "").isalnum():
            raise FrameworkError(
                message="Namespace must contain only alphanumeric characters, hyphens, and underscores",
                error_code="state_service.invalid_namespace_format",
                details={"provided_namespace": namespace},
                severity=ErrorSeverity.ERROR,
            )

    def write_state(
        self,
        namespace: str,
        data: dict[str, object],
        calling_service: str | None = None,
        calling_namespace: str | None = None,
    ) -> ActionResult:
        """Write state using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles validation and
        appropriate storage strategy (bootstrap vs plugin mode).
        Maintains architectural controls like field enhancement.

        Args:
            namespace: Target namespace for data writing
            data: Data to write
            calling_service: Optional calling service identifier
            calling_namespace: Optional calling namespace

        Returns:
            ActionResult with write status and details

        Raises:
            FrameworkError: If write fails
        """
        logger.debug(f"StateService.write_state called for namespace: {namespace}")

        # ARCHITECTURAL CONTROL #1: StateService populates standard field values
        enhanced_data = self.fields.add_standard_field_values_to_data(data, namespace)
        logger.debug("Enhanced data with standard field values")

        # Delegate to DatabaseOperationService
        logger.debug("Delegating write operation to DatabaseOperationService")
        return self._database_operation_service.write_state(namespace, enhanced_data, calling_service, calling_namespace)

    def read_state(self, namespace: str, query: dict[str, object]) -> ActionResult:
        """Read state using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles validation and
        appropriate storage access (bootstrap vs plugin mode).

        Args:
            namespace: Target namespace to read from
            query: Query parameters for data retrieval

        Returns:
            ActionResult with retrieved data

        Raises:
            FrameworkError: If read fails
        """
        return self._database_operation_service.read_state(namespace, query)

    def update_state(self, namespace: str, query: dict[str, object], updates: dict[str, object]) -> ActionResult:
        """Update state using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles validation and
        appropriate storage operations (bootstrap vs plugin mode).

        Args:
            namespace: Target namespace for updates
            query: Query to identify records to update
            updates: Update operations to apply

        Returns:
            ActionResult with update status and details

        Raises:
            FrameworkError: If update fails
        """
        logger.debug(f"Delegating update operation to DatabaseOperationService for namespace: {namespace}")
        return self._database_operation_service.update_state(namespace, query, updates)

    def upsert_state(self, namespace: str, data: dict[str, object]) -> ActionResult:
        """Upsert state using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles validation and
        appropriate storage operations (bootstrap vs plugin mode).

        IMPORTANT: This method expects the caller to provide an ID for conflict detection.
        For inserting new records without an ID, use write_state() instead.

        Args:
            namespace: Target namespace for upsert
            data: Data containing table, record, and conflict_columns

        Returns:
            ActionResult with upsert status and details

        Raises:
            FrameworkError: If upsert fails
        """
        logger.debug(f"Delegating upsert operation to DatabaseOperationService for namespace: {namespace}")
        return self._database_operation_service.upsert_state(namespace, data)

    def delete_records(self, namespace: str, query: dict[str, object]) -> ActionResult:
        """Delete records using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles validation and
        appropriate storage access (bootstrap vs plugin mode).

        Args:
            namespace: Target namespace for deletions
            query: Query to identify records to delete

        Returns:
            ActionResult with deletion status and details

        Raises:
            FrameworkError: If deletion fails
        """
        return self._database_operation_service.delete_records(namespace, query)

    def query_state(self, namespace: str, filters: dict[str, object]) -> ActionResult:
        """DEPRECATED alias for :meth:`read_state` — prefer ``read_state``.

        ``query_state`` is a second NAME for the ``read_state`` primitive, not a
        second primitive: every backend implements it by delegating (the
        postgres and rds plugins literally ``return self.read_state(...)``, and
        ``BootstrapDatabaseStorage`` now does too). New code should call
        :meth:`read_state` directly, or :meth:`query_ordered` when it wants a
        page rather than a complete filtered set. Existing call sites are being
        migrated in waves; this is not scheduled for removal until they are done.

        **The ``filters`` parameter is the WHOLE QUERY, not just its filter
        clause.** The name is historical and actively misleading — the dict is
        passed through unchanged and becomes ``read_state``'s ``query``, so it
        takes the same envelope::

            {"table": str,
             "filters": dict,        # the actual filter clause
             "limit": int,           # optional — compiled into SQL LIMIT
             "unbounded": bool}      # optional — consent to a scan over the cap

        In particular ``limit`` and ``unbounded`` WORK HERE and always have. A
        2026-08-15 census recorded these call sites as structurally unable to
        bound themselves; that was wrong, and it was wrong because nothing in
        this signature or docstring said the slot existed. It does. Pass a
        ``limit``. See ``ananta.services.state_service.read_bounds`` for the
        bound and why an over-cap read is refused rather than truncated.

        Args:
            namespace: Target namespace to query
            filters: The ``{table, filters, limit?, unbounded?}`` query envelope
                described above — NOT merely a filter mapping.

        Returns:
            ActionResult with the records, or error details

        Raises:
            FrameworkError: If query fails
        """
        return self._database_operation_service.query_state(namespace, filters)

    def query_ordered(self, namespace: str, data: dict[str, object]) -> ActionResult:
        """Ordered, bounded, tie-safe query using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles validation and
        appropriate storage access (bootstrap vs plugin mode).

        Args:
            namespace: Target namespace to query
            data: ``{table, filters, order_by, limit, after?, include_deleted?}``

        Returns:
            ActionResult with the ordered page in ``data.records``

        Raises:
            FrameworkError: If query fails
        """
        return self._database_operation_service.query_ordered(namespace, data)

    def acquire_lease(self, namespace: str, data: dict[str, object]) -> ActionResult:
        """Atomically acquire an expiry-fenced lease on a single row.

        Delegates directly to the bound state plugin's ``acquire_lease`` —
        like :meth:`transactional`, this is a runtime concurrency primitive
        (the compare-and-set is meaningless in bootstrap mode and needs no
        standard-field injection), so it bypasses the DatabaseOperationService
        bootstrap/standard-field path. See
        :meth:`ananta.interfaces.state_management_interface.StateManagementInterface.acquire_lease`
        for the ``data`` contract and the ``{"acquired": bool}`` result.

        Raises:
            FrameworkError: If no plugin is bound (bootstrap mode).
        """
        if self._state_plugin is None:
            raise FrameworkError(
                message="StateService.acquire_lease requires a bound state plugin",
                error_code="state_service.acquire_lease_unavailable",
                details={"namespace": namespace},
                severity=ErrorSeverity.ERROR,
            )
        return self._state_plugin.acquire_lease(namespace, data)

    def count(self, namespace: str, data: dict[str, object]) -> ActionResult:
        """Count rows in a filtered set (single scalar; no rows shipped).

        Like :meth:`acquire_lease`/:meth:`transactional`, the aggregate verbs
        BYPASS the DatabaseOperationService bootstrap path and delegate
        directly to the bound state plugin's facade. Their only consumers run
        in plugin mode (flow execution / inside ``transactional()``), so a
        bootstrap aggregate would be unreachable-by-construction and could only
        return a silently-wrong count off the crude in-memory shim — fail loud
        instead (Architect ruling A', 2026-06-22). See
        :meth:`ananta.interfaces.state_management_interface.StateManagementInterface.count`
        for the ``data`` contract and the ``data.result.value`` result.

        Raises:
            FrameworkError: If no plugin is bound (bootstrap mode).
        """
        return self._validate_state_plugin().count(namespace, data)

    def max_value(self, namespace: str, data: dict[str, object]) -> ActionResult:
        """Largest value of a column over a filtered set (bypass to plugin; A').

        See :meth:`count` for the bypass rationale and
        :meth:`ananta.interfaces.state_management_interface.StateManagementInterface.max_value`
        for the contract.

        Raises:
            FrameworkError: If no plugin is bound (bootstrap mode).
        """
        return self._validate_state_plugin().max_value(namespace, data)

    def min_value(self, namespace: str, data: dict[str, object]) -> ActionResult:
        """Smallest value of a column over a filtered set (bypass to plugin; A').

        See :meth:`count` for the bypass rationale and
        :meth:`ananta.interfaces.state_management_interface.StateManagementInterface.min_value`
        for the contract.

        Raises:
            FrameworkError: If no plugin is bound (bootstrap mode).
        """
        return self._validate_state_plugin().min_value(namespace, data)

    def transactional(self) -> AbstractContextManager[StateTransaction]:
        """Open an atomic multi-statement transaction.

        Delegates to the underlying state-management plugin's
        ``transactional()`` context manager (see
        :class:`ananta.interfaces.state_management_interface.StateTransaction`).
        Required by callers that need read-modify-write atomicity (e.g.
        agent_messaging cursor allocation).

        Raises:
            FrameworkError: If no plugin is bound (bootstrap mode) or
                the bound plugin does not expose ``transactional()``.
        """
        if self._state_plugin is None:
            raise FrameworkError(
                message="StateService.transactional requires a bound state plugin",
                error_code="state_service.transactional_unavailable",
                details={},
                severity=ErrorSeverity.ERROR,
            )
        fn = getattr(self._state_plugin, "transactional", None)
        if not callable(fn):
            raise FrameworkError(
                message=(f"State plugin {type(self._state_plugin).__name__} does not implement transactional()"),
                error_code="state_service.transactional_not_implemented",
                details={"plugin": type(self._state_plugin).__name__},
                severity=ErrorSeverity.ERROR,
            )
        return cast(AbstractContextManager[StateTransaction], fn())

    def execute_sql(
        self,
        sql_query: str,
        sql_params: list[object] | None = None,
        calling_service: str = "StateService",
        calling_namespace: str = "ananta.services.state_service",
    ) -> ActionResult:
        """Execute SQL using DatabaseOperationService.

        Delegates to DatabaseOperationService which handles appropriate
        storage access (bootstrap vs plugin mode).

        Args:
            sql_query: SQL query string to execute
            sql_params: Optional parameters for the SQL query
            calling_service: Reserved interface parameter, unused in this implementation
            calling_namespace: Reserved interface parameter, unused in this implementation

        Returns:
            ActionResult with query results or error details

        Raises:
            FrameworkError: If SQL execution fails
        """
        logger.debug(f"Delegating SQL execution to DatabaseOperationService: {sql_query[:100]}...")
        if sql_params:
            logger.debug(f"With parameters: {sql_params}")

        return self._database_operation_service.execute_sql(sql_query, sql_params)

    def list_namespaces(self) -> ActionResult:
        if self.bootstrap_mode:
            # ARCHITECTURE: Direct bootstrap namespace access (single-threaded processing)
            namespaces = list(self.memory_data.keys())
            return {
                "action_status": "completed",
                "data": {"namespaces": namespaces},
                "actions": [],
                "error": None,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        else:
            # Plugin mode - delegate to state plugin
            plugin = self._ensure_ready()
            return plugin.list_namespaces()

    def describe_schema(self, namespace: str) -> ActionResult:
        """Describe schema using SchemaManagementService.

        Delegates to SchemaManagementService which handles validation and
        appropriate storage access (bootstrap vs plugin mode).

        Args:
            namespace: Target namespace to describe

        Returns:
            ActionResult with schema definition

        Raises:
            FrameworkError: If retrieval fails
        """
        return self.schemas.describe_schema(namespace)
