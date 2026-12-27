"""InferenceService - Service wrapper for LLM inference operations.

This service provides a stable interface for LLM inference, allowing the underlying
inference provider plugin to be swapped without breaking consumer code.

Bootstrap Mode: NOT SUPPORTED (inference not needed during system startup)
Plugin Mode: Wraps default_inference_plugin (or configured alternative via env)
"""

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from ananta.constants import DEFAULT_INFERENCE_PLUGIN as DEFAULT_INFERENCE_PLUGIN
from ananta.core.domain.enums import ActionStatus
from ananta.core.domain.types import ActionResult
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.error_handling import FrameworkError
from ananta.interfaces.bootstrappable_service_interface import BootstrappableServiceInterface
from ananta.interfaces.inference_service_interface import (
    InferenceRequest,
    InferenceServiceInterface,
)
from ananta.services.inference_service.assembly_types import (
    PromptAssemblyRequest,
    PromptAssemblyResult,
)
from ananta.services.inference_service.interfaces.provider import InferenceProvider
from ananta.services.inference_service.vertex_resolver import (
    InferenceProviderResolver,
    VertexRouting,
)

if TYPE_CHECKING:
    from ananta.services.context_management.compaction_types import (
        CompactionRequest,
        WarmingRequest,
    )
    from ananta.services.context_management.config import ContextManagementConfig

logger = logging.getLogger(__name__)

# INF-03: stable token carried by every typed provider-vacancy error and the
# one boot-time vacancy warning. Consumers and smokes pin on this token, not
# on message prose.
VACANT_PROVIDER_TOKEN = "inference_service_vacant"

# Process-lifetime latch so the loud vacancy declaration reads ONCE per boot:
# two live sites construct InferenceService (startup_sequence
# _create_service_wrappers + ServiceManager) and would otherwise double-fire.
_vacancy_warning_emitted = False


def _warn_provider_vacant_once() -> None:
    """Emit the single loud boot-time vacancy declaration (INF-03)."""
    global _vacancy_warning_emitted
    if _vacancy_warning_emitted:
        logger.debug("inference_service VACANT (repeat construction — boot warning already emitted)")
        return
    _vacancy_warning_emitted = True
    logger.warning(
        "inference_service is VACANT: no provider bound in service_bindings.json and ANANTA_INFERENCE_PROVIDER unset. Completion and provider operations raise '%s' until a provider is bound.",
        VACANT_PROVIDER_TOKEN,
    )


def _qualify_provider(
    *,
    provider_name: str,
    plugin: InferenceProvider,
) -> ActionResult:
    """Run one private, bounded structured request against a ready provider."""
    schema: dict[str, Any] = {
        "type": "object",
        "required": ["qualified"],
        "properties": {"qualified": {"type": "boolean"}},
        "additionalProperties": False,
    }
    request = InferenceRequest(
        "Return exactly the JSON object required by the response schema.",
        temperature=0.0,
        max_tokens=16,
        response_schema=schema,
        use_structured_output=True,
        hide_from_context=True,
    )
    result = plugin.generate_completion(request)
    result_data = result.get("data", {})
    raw_result = result_data.get("result", {})
    completion = raw_result.get("completion") if isinstance(raw_result, dict) else None
    structured_result_valid = False
    if isinstance(completion, str):
        try:
            parsed = json.loads(completion)
        except json.JSONDecodeError:
            parsed = None
        structured_result_valid = parsed == {"qualified": True}
    return {
        "action_status": "completed",
        "actions": [],
        "data": {
            "provider": provider_name,
            "model": plugin.get_configured_model_name(),
            "completed": result.get("action_status") == "completed" and result.get("error") is None,
            "structured_result_valid": structured_result_valid,
        },
        "error": None,
    }


class _InferenceQualificationMixin:
    """Keeps the public provider probe outside the orchestration wrapper."""

    def qualify(self, *, state: dict[str, Any] | None = None) -> ActionResult:
        del state
        service = cast("InferenceService", self)
        plugin = service._ensure_provider_ready()
        return _qualify_provider(
            provider_name=service._inference_plugin_name or type(plugin).__name__,
            plugin=plugin,
        )


class InferenceService(_InferenceQualificationMixin, BootstrappableServiceInterface, InferenceServiceInterface):
    """Service wrapper for inference plugin providers.

    Provides stable interface for LLM inference operations, enabling provider
    swapping (local models, API services, etc.) without breaking consumer code.

    This is a "simple wrapper" - no bootstrap mode, no complex business logic,
    just provider abstraction for swappability.

    Inherits from InferenceServiceInterface to satisfy type contracts when
    passed to services expecting that interface (e.g., ContextManagementService).
    """

    def __init__(
        self,
        plugin_manager: PluginManager | None = None,
        inference_plugin_name: str | None = None,
        app_home: str = "",
        state_service: object | None = None,
        orchestrator: object | None = None,
    ):
        """Initialize InferenceService.

        Args:
            plugin_manager: Plugin manager instance (REQUIRED)
            inference_plugin_name: Override plugin name (default: from constants)
            app_home: Application home directory
            state_service: State service instance for plugin initialization
            orchestrator: Event orchestrator for platform service resolution

        Raises:
            FrameworkError: If plugin_manager is None
        """
        if plugin_manager is None:
            raise FrameworkError("InferenceService requires plugin_manager. Bootstrap mode not supported for inference operations.")

        if inference_plugin_name is None:
            # Try environment variable set by launch script
            import os

            inference_plugin_name = os.environ.get("ANANTA_INFERENCE_PROVIDER")

        if inference_plugin_name is None:
            _warn_provider_vacant_once()

        self._inference_plugin_name = inference_plugin_name
        self._inference_plugin: InferenceProvider | None = None
        self._pipeline_factory: Any = None  # Platform-owned PromptPipelineFactory
        self.app_home = app_home
        self._state_service = state_service
        self._orchestrator_ref = orchestrator
        self._flows_with_input_stored: set[str] = set()
        self._vertex_resolver = InferenceProviderResolver(
            plugin_manager=plugin_manager,
            state_service=state_service,
        )

        # Initialize via BootstrappableServiceInterface pattern
        super().__init__(plugin_manager)

        # Override plugin_manager type annotation for mypy
        self.plugin_manager: PluginManager = plugin_manager

    def _init_bootstrap(self) -> None:
        """Bootstrap mode not supported for inference service.

        Raises:
            FrameworkError: Always (bootstrap mode not supported)
        """
        raise FrameworkError("InferenceService does not support bootstrap mode. Inference operations require plugin provider.")

    def _init_plugin(self) -> None:
        """Initialize plugin mode - validation deferred until first use."""
        logger.debug(f"InferenceService initializing with plugin: {self._inference_plugin_name}")

    def _validate_inference_plugin(self) -> InferenceProvider:
        """Validate that inference plugin exists and implements InferenceProvider.

        Returns:
            The inference plugin typed as InferenceProvider

        Raises:
            FrameworkError: If the provider is declared vacant (INF-03), or the
                plugin is not found or doesn't implement InferenceProvider
        """
        if self._inference_plugin is None:
            if self._inference_plugin_name is None:
                raise FrameworkError(f"{VACANT_PROVIDER_TOKEN}: inference_service is declared VACANT — no provider plugin is bound. Completion and provider operations are unavailable; bind a provider in service_bindings.json (or set ANANTA_INFERENCE_PROVIDER).")
            plugin = self.plugin_manager.get_plugin(self._inference_plugin_name)

            if not isinstance(plugin, InferenceProvider):
                raise FrameworkError(f"Inference plugin '{self._inference_plugin_name}' does not implement InferenceProvider. Plugin type: {type(plugin)}")

            # isinstance check narrows type, no cast needed
            self._inference_plugin = plugin

            # CRITICAL: Notify plugin it's an active interface provider
            setter = getattr(plugin, "set_as_active_provider", None)
            if callable(setter):
                setter("InferenceProvider")
                logger.debug(f"Notified {self._inference_plugin_name} that it's active InferenceProvider")

        return self._inference_plugin

    def get_inference_provider(self) -> InferenceProvider | None:
        """Get the underlying inference provider plugin.

        Returns the validated inference plugin typed as InferenceProvider.
        Returns None if plugin is not yet initialized.

        This is the public API for accessing the provider - do not access
        _inference_plugin directly.
        """
        return self._inference_plugin

    def _ensure_provider_ready(self) -> InferenceProvider:
        """Ensure plugin exists, implements InferenceProvider, and is ready.

        Does NOT construct the pipeline factory — use ``_ensure_ready``
        for operations that need prompt assembly.
        """
        plugin = self._validate_inference_plugin()
        if not plugin.is_ready():
            error = plugin.readiness_error or "Unknown readiness error"
            raise FrameworkError(f"Inference plugin '{self._inference_plugin_name}' not ready: {error}")
        return plugin

    def _ensure_ready(self) -> InferenceProvider:
        """Ensure plugin is ready AND pipeline factory is constructed.

        Use for operations that need prompt assembly.  For simple
        provider operations (health checks, model info), use
        ``_ensure_provider_ready`` instead.
        """
        plugin = self._ensure_provider_ready()
        if self._pipeline_factory is None:
            self._initialize_pipeline_factory()
        return plugin

    def _initialize_pipeline_factory(self) -> None:
        """Create the PromptPipelineFactory from platform services.

        Constructs ``PipelineDependencies`` from orchestrator-resolved
        services.  No plugin involvement — all adapters wrap platform
        services directly.
        """
        from ananta.core.prompts.pipeline_construction import (
            build_pipeline_dependencies,
        )
        from ananta.core.prompts.pipeline_factory import PromptPipelineFactory

        if self._orchestrator_ref is None:
            raise FrameworkError("orchestrator_ref required for pipeline factory")

        context_config = self.get_context_management_config()
        deps = build_pipeline_dependencies(
            app_home=self.app_home,
            context_config=context_config,
            orchestrator=self._orchestrator_ref,
            state_service=self._state_service,
        )
        self._pipeline_factory = PromptPipelineFactory(deps)
        logger.info("InferenceService: PromptPipelineFactory initialized")

    def process_error(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        """Error-context inference: handle action errors and provide recovery.

        Route to a live session provider when bound. With a messaging
        directory, a turn without a live session ends as unserved. Without
        a directory the local provider handles the turn.
        """
        routed = self._route_vertex(is_error=True, state=state, params=params)
        if routed is not None:
            return routed
        self._ensure_ready()
        return self._execute_transaction(params, state)

    def process_results(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        """Result-processing inference: format results and determine next steps.

        Phase 5: short-circuit ABOVE ``_execute_transaction`` — see
        :meth:`process_error`.
        """
        routed = self._route_vertex(is_error=False, state=state, params=params)
        if routed is not None:
            return routed
        self._ensure_ready()
        return self._execute_transaction(params, state)

    def _route_vertex(
        self,
        *,
        is_error: bool,
        state: dict[str, Any],
        params: dict[str, Any],
    ) -> ActionResult | None:
        """Route to a session, end an unserved turn, or return None for local inference."""
        resolution = self._vertex_resolver.resolve(state)
        if resolution.routing is VertexRouting.PROVIDER:
            provider = resolution.provider
            if provider is None:
                raise FrameworkError(
                    "VertexRouting.PROVIDER with no provider — InferenceProviderResolver invariant violated",
                )
            if is_error:
                return provider.process_error(params, state)
            return provider.process_results(params, state)
        if resolution.routing is VertexRouting.DEFAULT and not self._vertex_resolver.has_inference_directory():
            return None

        flow_id = state.get("flow_id")
        flow_id = flow_id if isinstance(flow_id, str) and flow_id else None
        logger.warning(
            "inference vertex UNSERVED (%s): flow=%s role=%r instance=%r has no live provider",
            "process_error" if is_error else "process_results",
            flow_id,
            resolution.role,
            resolution.agent_instance_id,
        )
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "vertex_unserved": True,
                "role": resolution.role,
                "agent_instance_id": resolution.agent_instance_id,
                "flow_id": flow_id,
            },
            "actions": [],
            "error": None,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    def _execute_transaction(
        self,
        params: dict[str, Any],
        state: dict[str, Any],
    ) -> ActionResult:
        """Inference transaction entry point.

        Delegates to ``inference_transaction.execute`` which owns the
        full orchestration flow.
        """
        from ananta.services.inference_service.inference_transaction import (
            execute as execute_transaction,
        )

        plugin = self._inference_plugin
        if plugin is None or self._inference_plugin_name is None:
            raise FrameworkError("Inference plugin not initialized")

        return execute_transaction(
            plugin,
            self._inference_plugin_name,
            self._pipeline_factory,
            self._orchestrator_ref,
            self._state_service,  # type: ignore[arg-type]  # runtime is StateService
            self._flows_with_input_stored,
            params,
            state,
        )

    def assemble_prompt(
        self,
        request: PromptAssemblyRequest,
    ) -> PromptAssemblyResult:
        """Assemble a prompt via the platform-owned pipeline factory.

        Uses the ``PromptPipelineFactory`` constructed from the plugin's
        ``PipelineDependencies`` during first readiness check.

        Raises:
            FrameworkError: If plugin not available, not ready, or
                provider-only (no pipeline factory).
        """
        self._ensure_ready()

        from ananta.core.prompts.profiles import (
            INFERENCE_PROFILE,
            TEXT_COMPLETION_PROFILE,
            THINKING_ARTIFACT_PROFILE,
            THINKING_PROFILE,
        )
        from ananta.services.inference_service.assembly import (
            assemble_prompt as _assemble,
        )

        profiles = {
            "inference": INFERENCE_PROFILE,
            "thinking": THINKING_PROFILE,
            "thinking_artifact": THINKING_ARTIFACT_PROFILE,
            "text_completion": TEXT_COMPLETION_PROFILE,
        }
        profile = profiles.get(request.profile_name)
        if profile is None:
            raise FrameworkError(f"Unknown assembly profile: {request.profile_name!r}")

        return _assemble(request, profile, self._pipeline_factory)

    def validate_availability(self) -> ActionResult:
        """Check if inference service is available and responsive.

        Returns:
            ActionResult indicating service health

        Raises:
            FrameworkError: If plugin not available
        """
        plugin = self._ensure_provider_ready()
        return plugin.validate_availability()

    def get_model_info(self, model: str | None = None) -> ActionResult:
        """Get information about available model(s).

        Args:
            model: Optional specific model name (returns all if not specified)

        Returns:
            ActionResult with model information in data.result field

        Raises:
            FrameworkError: If plugin not available
        """
        # TODO: Implement model filtering when model parameter is provided to return specific model info
        _ = model  # Acknowledge parameter is part of public API
        plugin = self._ensure_provider_ready()
        return plugin.get_model_info()

    def is_ready(self) -> bool:
        """Check if the inference service is ready for use.

        Returns True if the underlying plugin is validated and ready.
        This method does not raise on unready state (use get_readiness_error for details).
        """
        if self._inference_plugin is None:
            # Plugin not yet validated - try to validate
            try:
                self._validate_inference_plugin()
            except FrameworkError:
                return False

        if self._inference_plugin is None:
            return False

        return self._inference_plugin.is_ready()

    def get_readiness_error(self) -> str | None:
        """Get the error message if not ready, None if ready.

        Returns detailed error message explaining why the service is not ready,
        or None if the service is ready for use.
        """
        if self._inference_plugin is None:
            try:
                self._validate_inference_plugin()
            except FrameworkError as e:
                return str(e)

        if self._inference_plugin is None:
            return f"Inference plugin '{self._inference_plugin_name}' not found"

        return self._inference_plugin.readiness_error

    def generate_completion(self, request: InferenceRequest) -> ActionResult:
        """Generate completion from inference model (low-level provider method).

        Args:
            request: Structured inference request with messages and config.

        Returns:
            ActionResult with completion response.

        Raises:
            FrameworkError: If plugin not available or request fails.
        """
        plugin = self._ensure_provider_ready()
        return plugin.generate_completion(request)

    def get_configured_model_name(self) -> str:
        """Get the configured model name for this inference provider.

        Returns:
            The model name configured in the plugin (e.g., 'meta-llama-3.1-8b-instruct')

        Raises:
            FrameworkError: If plugin not available or no model configured
        """
        plugin = self._ensure_provider_ready()
        return plugin.get_configured_model_name()

    def generate_compaction_summary(self, request: "CompactionRequest") -> str:
        """Generate compaction summary. Delegates to inference plugin.

        Args:
            request: The compaction request with messages and config.

        Returns:
            Generated summary text.

        Raises:
            FrameworkError: If plugin doesn't implement ContextManagementContract.
        """
        from ananta.interfaces.context_management_contract import ContextManagementContract

        plugin = self._ensure_provider_ready()

        if not isinstance(plugin, ContextManagementContract):
            raise FrameworkError("Inference plugin does not implement ContextManagementContract")

        return plugin.generate_compaction_summary(request)

    def warm_cache(self, request: "WarmingRequest") -> bool:
        """Warm KV cache. Delegates to inference plugin.

        Args:
            request: The warming request with messages and config.

        Returns:
            True if warming succeeded.

        Raises:
            FrameworkError: If plugin doesn't implement ContextManagementContract.
        """
        from ananta.interfaces.context_management_contract import ContextManagementContract

        plugin = self._ensure_provider_ready()

        if not isinstance(plugin, ContextManagementContract):
            raise FrameworkError("Inference plugin does not implement ContextManagementContract")

        return plugin.warm_cache(request)

    def get_context_management_config(self) -> "ContextManagementConfig":
        """Get context management config from inference plugin.

        Note: This method does NOT require the plugin to be fully ready.
        Config is loaded during plugin initialization and accessible before
        provider verification completes.

        Returns:
            ContextManagementConfig from the inference plugin.

        Raises:
            FrameworkError: If plugin not found or doesn't implement ContextManagementContract.
        """
        from ananta.interfaces.context_management_contract import ContextManagementContract

        # INF-03 (Reviewer-A B1): under a declared-vacant provider there is no
        # plugin to supply this config, but the consumers are provider-
        # independent (boot wires DiscoveryService + ContextService from it).
        # Return the vacant-state constant during boot. This method is
        # pre-readiness CONFIG, not inference execution; every real inference
        # operation still raises typed via _validate_inference_plugin.
        if self._inference_plugin_name is None:
            from ananta.services.context_management.config import (
                VACANT_PROVIDER_CONTEXT_CONFIG,
            )

            logger.debug("get_context_management_config: provider VACANT — serving VACANT_PROVIDER_CONTEXT_CONFIG (INF-03)")
            return VACANT_PROVIDER_CONTEXT_CONFIG

        # Use _validate_inference_plugin instead of _ensure_ready - config is
        # available during initialization, before readiness check passes
        plugin = self._validate_inference_plugin()

        if not isinstance(plugin, ContextManagementContract):
            raise FrameworkError("Inference plugin does not implement ContextManagementContract")

        return plugin.get_context_management_config()
