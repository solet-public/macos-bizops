import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ananta.core.domain.error_codes import ErrorCode
from ananta.core.domain.types import ActionResult, ErrorDetail
from ananta.core.plugins.plugin_base import PluginBase
from ananta.core.plugins.plugin_contracts import ActionStatus
from ananta.core.prompts.stages import (
    FormatStage,
)
from ananta.error_handling import PluginError
from ananta.interfaces import (
    InferenceRequest,
    InferenceServiceUnavailableError,
)
from ananta.interfaces.context_management_contract import ContextManagementContract
from ananta.interfaces.state_aware_plugin import StateAwarePlugin
from ananta.logging_setup import configure_plugin_logging
from ananta.services.context_management.compaction_types import (
    CompactionRequest,
    WarmingRequest,
)
from ananta.services.context_management.config import ContextManagementConfig
from ananta.services.inference_service.interfaces import (
    InferenceProvider,
)
from ananta.types.column_types import ColumnType
from ananta.types.schema_types import (
    ColumnDefinition,
    SchemaDefinition,
    TableSchema,
)

from .provider_settings import (
    config_schema,
    read_context_management_config,
    require_provider_config,
)
from .providers.lm_studio_provider import LMStudioProvider
from .startup_work import StartupWork
from .summary_completion import SummaryCompletion

if TYPE_CHECKING:
    from ananta.services.inference_service.interfaces.provider import InferenceDefaults


class Plugin(
    PluginBase,
    StateAwarePlugin,
    InferenceProvider,
    ContextManagementContract,
):
    """Default Inference Plugin - LM Studio Only.

    Implements:
    - InferenceProvider: Internal, non-decorated lifecycle methods

    Single provider (LM Studio), no fallback, fail-fast on errors.
    """

    def __init__(self) -> None:
        super().__init__()
        self.name = "default_inference_plugin"
        self.logger: logging.Logger = logging.getLogger(self.name)
        self.provider: LMStudioProvider | None = None
        self.action_factory = None  # Will be injected by ActionProcessor
        self.state_service = None  # Will be injected by framework via set_state_service()

        # The text a summary puts first (read in prepare_for_readiness)
        self._system_text: str | None = None

        self._startup_work = StartupWork(
            self.name,
            get_provider=lambda: self.provider,
            validate_availability=lambda: self.validate_availability(),
            set_ready=lambda: self.set_ready(),
            get_logger=lambda: self.logger,
        )
        self._summary_completion = SummaryCompletion(
            self.name,
            get_provider=lambda: self.provider,
            get_system_text=lambda: self._system_text,
            get_logger=lambda: self.logger,
            require_ready=lambda: self._require_ready_for_inference(),
        )

    def _require_ready_for_inference(self) -> None:
        """Reject every direct provider path while LM Studio is still unavailable."""
        if self.is_ready():
            return
        error_message = self.get_readiness_error() or "LM Studio is not ready"
        raise InferenceServiceUnavailableError(
            error_message,
            details={"plugin": self.name, "readiness_error": error_message},
        )

    def prepare_for_readiness(self) -> None:
        """Initialize plugin and LM Studio provider.

        Fail fast for invalid platform wiring and configuration. A configured
        but not-yet-running LM Studio is boot-optional: the plugin enters an
        explicit unready state and retries in the background.
        """
        # Get APP_HOME from orchestrator (injected before prepare_for_readiness)
        if not self.orchestrator_ref:
            raise RuntimeError(f"{self.name}: orchestrator_ref not injected - cannot initialize")

        self._app_home = getattr(self.orchestrator_ref, "APP_HOME", None)
        if not self._app_home:
            raise RuntimeError(f"{self.name}: Application directory not configured - plugin cannot initialize")

        # Initialize config provider from config file - REQUIRED (no fallback)
        config_manager = getattr(self.orchestrator_ref, "config_manager", None)
        if config_manager is None:
            raise RuntimeError(f"{self.name}: config_manager not available - plugin requires configuration")

        config = config_manager.get_plugin_config_provider(self.name)
        if not config:
            raise RuntimeError(f"{self.name}: Plugin configuration not found - ensure config file exists at profile/config/plugins/{self.name}.json")

        self.config_provider = config
        self.logger = configure_plugin_logging(self._app_home, self.name, self.config_provider)
        self.logger.debug(f"Initializing {self.name} plugin")

        # Initialize LM Studio provider from config - REQUIRED fields (no defaults)
        require_provider_config(self.name, self.config_provider)
        assert self.config_provider is not None  # Validated above

        lm_studio_url = str(self.config_provider.get("base_url"))
        lm_studio_model = str(self.config_provider.get("model"))
        timeout = self.config_provider.get_int("timeout_seconds")
        self._default_temperature = self.config_provider.get_float("temperature")
        self._default_max_tokens = self.config_provider.get_int("max_tokens")

        self.logger.debug(f"Config loaded: base_url={lm_studio_url}, model={lm_studio_model}, timeout={timeout}, temperature={self._default_temperature}, max_tokens={self._default_max_tokens}")

        self.provider = LMStudioProvider(lm_studio_url, lm_studio_model, timeout)
        self.logger.debug(f"LM Studio provider initialized: {lm_studio_url}, model={lm_studio_model}")

        if not self._app_home:
            raise RuntimeError(f"{self.name}: APP_HOME not set - cannot initialize pipeline")

        prompts_dir = Path(self._app_home) / "config" / "prompts"
        if not prompts_dir.exists():
            raise RuntimeError(f"{self.name}: prompts_dir not found at {prompts_dir} - cannot initialize pipeline")

        self._system_text = FormatStage(prompts_dir)._load_global_system()

        # The inference server is deliberately not contacted before router
        # registration.  Cold guests load both models asynchronously and an
        # early probe/pre-warm competes with the embeddings model that setup
        # needs to qualify first.
        self.set_ready()

    def start_post_registration_work(self) -> None:
        """Begin optional inference validation only after router activation."""
        assert self.logger is not None
        result = self.validate_availability()
        if result.get("action_status") == ActionStatus.ERROR.value:
            assert self.config_provider is not None
            endpoint = str(self.config_provider.get("base_url"))
            error_message = f"Inference server not available at {endpoint} after router registration"
            self.set_error(error_message)
            self.logger.warning("%s — waiting", error_message)
            self._startup_work.start_availability_retry()
            return
        self.set_ready()
        self._startup_work.start_prewarm_retry()

    def set_action_factory(self, action_factory: Any) -> None:
        """ActionFactory injection method for ActionFactory-centered architecture."""
        self.action_factory = action_factory
        if self.logger:
            self.logger.debug(f"ActionFactory injected into {self.name}")

    def set_state_service(self, state_service: Any) -> None:
        """State service injection — called by framework during plugin wiring."""
        self.state_service = state_service
        if self.logger:
            self.logger.info("State service injected into %s", self.name)

    def get_schema_definitions(self) -> list[SchemaDefinition]:
        sessions_table = TableSchema(
            table_name="inference_sessions",
            columns={
                "session_id": ColumnDefinition(type=ColumnType.TEXT, unique=True),
                "model_name": ColumnDefinition(type=ColumnType.TEXT),
                "provider_name": ColumnDefinition(type=ColumnType.TEXT),
                "configuration": ColumnDefinition(type=ColumnType.TEXT),
                "status": ColumnDefinition(type=ColumnType.TEXT),
            },
            id_prefix="iss",
        )

        usage_metrics_table = TableSchema(
            table_name="usage_metrics",
            columns={
                "metric_id": ColumnDefinition(type=ColumnType.TEXT, unique=True),
                "session_id": ColumnDefinition(type=ColumnType.TEXT),
                "provider_name": ColumnDefinition(type=ColumnType.TEXT),
                "model_name": ColumnDefinition(type=ColumnType.TEXT),
                "tokens_used": ColumnDefinition(type=ColumnType.INTEGER),
                "request_count": ColumnDefinition(type=ColumnType.INTEGER),
                "timestamp": ColumnDefinition(type=ColumnType.DATETIME),
            },
            id_prefix="usm",
        )

        return [
            SchemaDefinition(
                namespace="default_inference_plugin",
                tables={
                    "inference_sessions": sessions_table,
                    "usage_metrics": usage_metrics_table,
                },
            )
        ]

    def get_context_management_config(self) -> ContextManagementConfig:
        return read_context_management_config(self.name, getattr(self, "config_provider", None))

    _ACTION_MAX_TOKENS = 16384

    def get_inference_defaults(self) -> "InferenceDefaults":
        """Return provider-configured inference defaults."""
        from ananta.services.inference_service.interfaces.provider import InferenceDefaults

        assert self.config_provider is not None
        action_temp = self.config_provider.get_float(
            "context.discovery_intent_temperature",
        )
        return InferenceDefaults(
            temperature=self._default_temperature,
            max_tokens=self._default_max_tokens,
            action_vertex_temperature=action_temp,
            action_vertex_max_tokens=self._ACTION_MAX_TOKENS,
        )

    def generate_completion(self, request: InferenceRequest) -> ActionResult:
        """Generate completion via LM Studio - INTERNAL HELPER METHOD.

        This method should NOT be exposed as a plugin action.

        Delegates to provider.
        """
        self._require_ready_for_inference()

        if not self.provider:
            raise InferenceServiceUnavailableError(
                "LM Studio provider not initialized. Call prepare_for_readiness first.",
                details={"plugin": self.name},
            )

        return self.provider.generate_completion(request)

    def validate_availability(self) -> ActionResult:
        """Check LM Studio availability - INTERNAL HELPER METHOD.

        Delegates to provider.
        """
        if not self.provider:
            error_detail: ErrorDetail = {
                "type": "InferenceError",
                "code": "inference.provider_not_initialized",
                "message": "Provider not initialized",
                "details": {},
                "severity": "ERROR",
                "timestamp": datetime.now(UTC).isoformat(),
            }
            return {
                "action_status": ActionStatus.ERROR.value,
                "actions": [],
                "data": {"available": False, "provider": "lm_studio"},
                "error": error_detail,
                "timestamp": datetime.now(UTC).isoformat(),
            }

        return self.provider.validate_availability()

    def get_model_info(self) -> ActionResult:
        """Get LM Studio model information - INTERNAL HELPER METHOD.

        Delegates to provider.
        """
        if not self.provider:
            error_detail: ErrorDetail = {
                "type": "InferenceError",
                "code": "inference.provider_not_initialized",
                "message": "Provider not initialized",
                "details": {},
                "severity": "ERROR",
                "timestamp": datetime.now(UTC).isoformat(),
            }
            return {
                "action_status": ActionStatus.ERROR.value,
                "actions": [],
                "data": {},
                "error": error_detail,
                "timestamp": datetime.now(UTC).isoformat(),
            }

        return self.provider.get_model_info()

    def get_configured_model_name(self) -> str:
        """Get the configured model name for this inference provider.

        Returns:
            The model name configured in the plugin (e.g., 'meta-llama-3.1-8b-instruct')

        Raises:
            PluginError: If no model is configured
        """
        if not self.provider:
            raise PluginError(
                message="Cannot get model name: provider not initialized",
                error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
                plugin_name=self.name,
            )
        model_name = self.provider.model
        if not model_name:
            raise PluginError(
                message="No model configured in provider",
                error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
                plugin_name=self.name,
            )
        return model_name

    def generate_compaction_summary(self, request: CompactionRequest) -> str:
        return self._summary_completion.generate_compaction_summary(request)

    def warm_cache(self, request: WarmingRequest) -> bool:
        """Warm KV cache with context. Required if warming_enabled=True.

        Cache warming populates the LLM's KV cache with context, but does NOT
        require a response. The goal is to have the model process the context
        so subsequent requests benefit from cached attention matrices.

        Args:
            request: The warming request with messages and config.

        Returns:
            True if warming succeeded.

        Raises:
            PluginError: If the provider call fails (network, timeout, etc).
        """
        self._require_ready_for_inference()

        if not self.provider:
            raise PluginError(
                message="Cannot warm cache: provider not initialized",
                error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
                plugin_name=self.name,
            )

        # Build prompt from messages for cache warming
        messages_text = "\n".join(f"[{msg.get('role', 'unknown')}]: {msg.get('content', '')}" for msg in request.messages)

        prompt = f"""[Context Restoration]
The following is the conversation history being restored to cache:
{messages_text}

Acknowledge receipt with a brief confirmation."""

        # Send to provider to warm KV cache
        # Empty completion is acceptable - the goal is cache population, not response text
        req = InferenceRequest(
            prompt=prompt,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
            use_structured_output=False,
        )
        result = self.provider.generate_completion(req)

        # Check for actual errors (network, timeout), but NOT empty completion
        if result.get("action_status") != ActionStatus.COMPLETED.value:
            error_detail = result.get("error")
            error_msg = error_detail.get("message", "Unknown error") if error_detail else "Unknown error"
            raise PluginError(
                message=f"Cache warming failed: {error_msg}",
                error_code=ErrorCode.PLUGIN_EXECUTION_ERROR,
                plugin_name=self.name,
            )

        # Empty completion is acceptable for warming - KV cache was populated
        return True

    @property
    def service_interfaces(self) -> tuple[type, ...]:
        """Declare that this plugin satisfies InferenceProvider."""
        return (InferenceProvider,)

    @property
    def supported_interface_versions(self) -> dict[type, str]:
        return {InferenceProvider: "1.0.0"}

    def get_config_schema(self) -> dict[str, object]:
        """Declare configuration schema for the inference plugin.

        Returns JSON Schema for setup flow to generate UI/prompts.
        """
        return config_schema()


# REMOVED: Module-level execute aliases per no-back-compat policy.
# Access the plugin through the service wrapper (InferenceService) instead.
