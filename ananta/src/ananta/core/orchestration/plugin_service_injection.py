"""Hand the services of the action components to the plugins."""

import logging

from ananta.constants import NOTES_MAX_LENGTH
from ananta.core.actions.action_factory import ActionFactory
from ananta.core.actions.action_processor import OrchestratorProtocol
from ananta.core.plugins.plugin_manager import PluginManager
from ananta.services.state_service import StateService

logger = logging.getLogger(__name__)


def _inject_service_into_plugin(
    plugin: object,
    plugin_name: str,
    setter_name: str,
    service: object | None,
    service_name: str,
) -> None:
    """Inject a single service into a plugin if it has the setter method."""
    if service is None:
        return
    if not hasattr(plugin, setter_name):
        return
    getattr(plugin, setter_name)(service)
    logger.debug(f"ActionCoordinator: {service_name} injected into {plugin_name}")


def _inject_all_services_into_plugin(
    plugin: object,
    plugin_name: str,
    state_service: StateService,
    blob_storage_service: object | None,
    embedding_service: object | None,
    action_factory: ActionFactory | None,
) -> None:
    """Inject all available services into a single plugin."""
    logger.debug(f"ActionCoordinator: Injecting services into plugin: {plugin_name}")

    _inject_service_into_plugin(plugin, plugin_name, "set_state_service", state_service, "state_service")
    _inject_service_into_plugin(
        plugin,
        plugin_name,
        "set_blob_storage_service",
        blob_storage_service,
        "blob_storage_service",
    )
    _inject_service_into_plugin(plugin, plugin_name, "set_embedding_service", embedding_service, "embedding_service")
    _inject_service_into_plugin(plugin, plugin_name, "set_action_factory", action_factory, "action_factory")


def inject_plugin_services(
    plugin_manager: PluginManager,
    state_service: StateService,
    orchestrator_ref: OrchestratorProtocol,
    action_factory: ActionFactory | None,
    blob_storage_service: object | None,
    embedding_service: object | None = None,
) -> None:
    """Inject services into plugins for action processing."""
    logger.debug("ActionCoordinator: Injecting services into plugins")
    try:
        for plugin_name, plugin in plugin_manager.plugins.items():
            _inject_all_services_into_plugin(plugin, plugin_name, state_service, blob_storage_service, embedding_service, action_factory)
            if not hasattr(plugin, "submit_action_definition"):
                _inject_submit_action_definition(plugin, plugin_name, orchestrator_ref, action_factory)
        logger.debug("ActionCoordinator: Plugin service injection complete - plugins ready")
    except Exception as e:
        logger.error(f"ActionCoordinator: Failed to inject services into plugins: {e}")
        raise


def _inject_submit_action_definition(plugin: object, plugin_name: str, orchestrator_ref: OrchestratorProtocol, action_factory: ActionFactory | None) -> None:
    """Inject submit_action_definition method into plugin."""
    logger.debug(f"ActionCoordinator: Injecting submit_action_definition method into {plugin_name}")

    # Create a method that submits action definitions through ActionFactory → Database
    def submit_action_definition(action_definition: dict[str, object], context: dict[str, object] | None = None) -> object:
        """Submit action definition through ActionFactory → Database (database-first approach)

        Args:
            action_definition: The action definition to submit
            context: Optional context for template substitution (e.g., conversation_history, session data)
        """
        try:
            logger.debug(f"ActionCoordinator: Processing action definition: {action_definition.get('name')}")
            logger.debug(f"ActionCoordinator: Context provided: {context is not None}")

            # Add session_id and flow_id for database correlation
            action_definition_with_correlation = action_definition.copy()
            # Type narrow: get attributes safely
            current_session_id = getattr(orchestrator_ref, "current_session_id", None) if hasattr(orchestrator_ref, "current_session_id") else None
            current_flow_id = getattr(orchestrator_ref, "current_flow_id", None) if hasattr(orchestrator_ref, "current_flow_id") else None
            action_definition_with_correlation["session_id"] = current_session_id
            action_definition_with_correlation["flow_id"] = current_flow_id

            notes_value = action_definition_with_correlation.get("notes")
            if not isinstance(notes_value, str) or not notes_value.strip():
                process_key = action_definition_with_correlation.get("process_key", "unknown")
                action_definition_with_correlation["notes"] = f"Coordinator submitting {process_key} on behalf of {plugin_name}."[:NOTES_MAX_LENGTH]

            # Use ActionFactory.submit_action_definition() for database-first approach with context
            if action_factory is None:
                raise RuntimeError("ActionFactory not initialized - ensure _initialize_action_system was called")
            # submit_action_definition returns action_id str and raises on failure
            action_id = action_factory.submit_action_definition(action_definition_with_correlation, context)
            logger.debug(f"ActionCoordinator: Action stored in database with ID: {action_id}")

            # If action has result_processor, store it in database with action
            if "result_processor" in action_definition:
                action_recorder = orchestrator_ref.action_recorder
                if action_recorder is not None:
                    action_recorder.update_action_result(
                        action_id,
                        {"result_processor": action_definition["result_processor"]},
                    )
                    logger.debug(f"ActionCoordinator: result_processor stored in database for action {action_id}")
                else:
                    raise RuntimeError("ActionCoordinator: orchestrator_ref missing action_recorder attribute")

            return action_id

        except Exception as e:
            logger.error(f"ActionCoordinator: FAIL-FAST action storage failed: {e}")
            raise  # FAIL-FAST: No fallback mechanisms

    # Use setattr to dynamically add the method to the plugin object
    plugin.submit_action_definition = submit_action_definition  # type: ignore[attr-defined]
    logger.debug(f"ActionCoordinator: submit_action_definition method injected into {plugin_name}")
