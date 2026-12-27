"""Reading and checking of the default inference plugin's settings."""

from typing import Any

from ananta.core.domain.error_codes import ErrorCode
from ananta.error_handling import PluginError
from ananta.services.context_management.config import ContextManagementConfig
from ananta.services.context_management.types import (
    ContextIdSource,
    ContextMode,
)


def read_context_management_config(name: str, config_provider: Any) -> ContextManagementConfig:
    """Get context management configuration for this plugin.

    Reads configuration from config provider. ALL keys are required.
    Plugin MUST fail to load if any field missing.

    Raises:
        PluginError: If config provider is not initialized or required keys are missing
    """
    config = _get_validated_config_provider(name, config_provider)
    _validate_required_context_config_keys(name, config)

    # Parse enums
    context_mode = _parse_context_mode(name, config)
    context_id_source = _parse_context_id_source(name, config)
    context_id_address_key = _validate_address_key(name, config, context_id_source)

    # Validate numeric constraints - all count fields must be positive
    positive_int_keys = [
        "context.chars_per_token",
        "context.warm_max_tokens",
        "context.max_char_count",
        "context.soft_max_char_count",
        "context.target_char_count",
        "context.precache_char_count",
        "context.min_summary_tokens",
        "context.discovery_intent_max_tokens",
        "context.attachment_scan_limit",
        "context.model_context_tokens",
    ]
    for key in positive_int_keys:
        _validate_positive_integer_config(name, config, key)

    # Validate threshold hierarchy
    _validate_threshold_hierarchy(name, config)

    # Validate similarity threshold range
    _validate_similarity_threshold(name, config)

    return ContextManagementConfig(
        context_mode=context_mode,
        context_id_source=context_id_source,
        context_id_address_key=context_id_address_key,
        supports_compaction=config.get_bool("context.supports_compaction"),
        supports_clear=config.get_bool("context.supports_clear"),
        auto_compact=config.get_bool("context.auto_compact"),
        warming_enabled=config.get_bool("context.warming_enabled"),
        max_char_count=config.get_int("context.max_char_count"),
        soft_max_char_count=config.get_int("context.soft_max_char_count"),
        target_char_count=config.get_int("context.target_char_count"),
        precache_char_count=config.get_int("context.precache_char_count"),
        warm_max_tokens=config.get_int("context.warm_max_tokens"),
        warm_temperature=config.get_float("context.warm_temperature"),
        summary_temperature=config.get_float("context.summary_temperature"),
        chars_per_token=config.get_int("context.chars_per_token"),
        min_summary_tokens=config.get_int("context.min_summary_tokens"),
        discovery_intent_max_tokens=config.get_int("context.discovery_intent_max_tokens"),
        discovery_intent_temperature=config.get_float("context.discovery_intent_temperature"),
        discovery_min_similarity_threshold=config.get_float("context.discovery_min_similarity_threshold"),
        attachment_scan_limit=config.get_int("context.attachment_scan_limit"),
        model_context_tokens=config.get_int("context.model_context_tokens"),
    )


def require_provider_config(name: str, config_provider: Any) -> None:
    """Validate all required provider config keys are present (no defaults)."""
    if not config_provider:
        raise RuntimeError(f"{name}: Config provider not initialized")

    required_keys = [
        "base_url",
        "model",
        "timeout_seconds",
        "temperature",
        "max_tokens",
    ]
    missing_keys = [key for key in required_keys if config_provider.get(key) is None]
    if missing_keys:
        raise RuntimeError(f"{name}: Missing required config keys: {', '.join(missing_keys)}. These must be set in profile/config/plugins/{name}.json")


def _get_validated_config_provider(name: str, config_provider: Any) -> Any:
    """Get and validate config provider exists."""
    if config_provider is None:
        raise PluginError(
            message="Config provider not initialized",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )
    return config_provider


def _validate_required_context_config_keys(name: str, config: Any) -> None:
    """Validate all required context config keys are present."""
    required_keys = [
        "context.mode",
        "context.id_source",
        "context.supports_compaction",
        "context.supports_clear",
        "context.auto_compact",
        "context.warming_enabled",
        "context.max_char_count",
        "context.soft_max_char_count",
        "context.target_char_count",
        "context.precache_char_count",
        "context.warm_max_tokens",
        "context.warm_temperature",
        "context.summary_temperature",
        "context.chars_per_token",
        "context.min_summary_tokens",
        "context.discovery_intent_max_tokens",
        "context.discovery_intent_temperature",
        "context.discovery_min_similarity_threshold",
        "context.attachment_scan_limit",
        "context.model_context_tokens",
    ]
    missing_keys = [key for key in required_keys if config.get(key) is None]
    if missing_keys:
        raise PluginError(
            message=f"Missing required context config keys: {', '.join(missing_keys)}",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )


def _parse_context_mode(name: str, config: Any) -> ContextMode:
    """Parse and validate context mode enum."""
    mode_str = str(config.get("context.mode"))
    try:
        return ContextMode(mode_str)
    except ValueError as e:
        valid_modes = ", ".join(f"'{m.value}'" for m in ContextMode)
        raise PluginError(
            message=f"Invalid context.mode '{mode_str}': must be {valid_modes}",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        ) from e


def _parse_context_id_source(name: str, config: Any) -> ContextIdSource:
    """Parse and validate context ID source enum."""
    source_str = str(config.get("context.id_source"))
    try:
        return ContextIdSource(source_str)
    except ValueError as e:
        valid_sources = ", ".join(f"'{s.value}'" for s in ContextIdSource)
        raise PluginError(
            message=f"Invalid context.id_source '{source_str}': must be {valid_sources}",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        ) from e


def _validate_address_key(name: str, config: Any, source: ContextIdSource) -> str | None:
    """Validate address_key is present when required."""
    address_key_value = config.get("context.id_address_key")
    context_id_address_key = str(address_key_value) if address_key_value else None
    if source == ContextIdSource.ADDRESS_BOOK and not context_id_address_key:
        raise PluginError(
            message="context.id_address_key required when context.id_source is 'address_book'",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )
    return context_id_address_key


def _validate_positive_integer_config(name: str, config: Any, key: str) -> None:
    """Validate a config key is a positive integer."""
    value = config.get_int(key)
    if value <= 0:
        raise PluginError(
            message=f"{key} must be > 0, got {value}",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )


def _validate_threshold_hierarchy(name: str, config: Any) -> None:
    """Validate threshold hierarchy constraints (char-based only)."""
    max_char = config.get_int("context.max_char_count")
    soft_max_char = config.get_int("context.soft_max_char_count")
    target_char = config.get_int("context.target_char_count")

    if soft_max_char >= max_char:
        raise PluginError(
            message=f"soft_max_char_count ({soft_max_char}) must be < max_char_count ({max_char})",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )
    if target_char >= soft_max_char:
        raise PluginError(
            message=f"target_char_count ({target_char}) must be < soft_max_char_count ({soft_max_char})",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )


def _validate_similarity_threshold(name: str, config: Any) -> None:
    """Validate similarity threshold is in valid range (0, 1].

    Similarity threshold must be > 0 (otherwise discovery always returns no_matches)
    and <= 1 (maximum possible cosine similarity).
    """
    threshold = config.get_float("context.discovery_min_similarity_threshold")
    if threshold <= 0:
        raise PluginError(
            message=f"discovery_min_similarity_threshold ({threshold}) must be > 0",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )
    if threshold > 1:
        raise PluginError(
            message=f"discovery_min_similarity_threshold ({threshold}) must be <= 1",
            error_code=ErrorCode.PLUGIN_CONFIG_ERROR,
            plugin_name=name,
        )


def config_schema() -> dict[str, object]:
    """Declare configuration schema for the inference plugin.

    Returns JSON Schema for setup flow to generate UI/prompts.
    """
    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "Default Inference Plugin",
        "description": ("Configuration for LLM inference service (LM Studio, Ollama, or OpenAI-compatible)"),
        "type": "object",
        "required": ["base_url", "model"],
        "properties": {
            "base_url": {
                "type": "string",
                "format": "uri",
                "title": "API Base URL",
                "description": "Base URL for the inference API endpoint",
                "default": "http://localhost:1234/v1",
                "examples": [
                    "http://localhost:1234/v1",
                    "http://host.docker.internal:1234/v1",
                    "https://api.openai.com/v1",
                    "http://localhost:11434/v1",
                ],
                "x-group": "connection",
                "x-order": 1,
            },
            "model": {
                "type": "string",
                "title": "Model Name",
                "description": "Name of the LLM model to use for inference",
                "default": "meta-llama-3.1-8b-instruct",
                "examples": [
                    "meta-llama-3.1-8b-instruct",
                    "llama-3.1-8b-instruct",
                    "gpt-4o",
                    "gpt-4o-mini",
                    "claude-3-5-sonnet-20241022",
                ],
                "x-group": "connection",
                "x-order": 2,
            },
            "api_key": {
                "type": "string",
                "title": "API Key",
                "description": ("API key for authentication (required for OpenAI/Anthropic, optional for local providers)"),
                "x-secret": True,
                "x-group": "security",
                "x-order": 1,
            },
            "timeout_seconds": {
                "type": "integer",
                "title": "Timeout",
                "description": ("Request timeout in seconds (inference can take longer than embeddings)"),
                "default": 120,
                "minimum": 10,
                "maximum": 600,
                "x-group": "advanced",
                "x-order": 1,
            },
        },
        "x-test-endpoint": "/v1/chat/completions",
        "x-test-method": "validate_availability",
    }
