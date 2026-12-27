"""
Actions Package

Manages the complete action lifecycle from definition through execution.

This package provides:
- Action management and orchestration
- Action factory and creation
- Action processing and execution
- Action validation
- Action queue management
- Action registration and metadata
- Action statistics and tracking
- Action-specific services

Modules:
- action_factory: Action creation
- action_processor: Action processing
- action_queue_poller: Queue management
- action_validator: Validation
- action_template_validator: Template validation
- action_definition_manager: Definition management
- action_metadata: Metadata handling
- action_suggestion_service: Suggestions
- action_submission_types: Type definitions
"""

__all__ = [
    "action_factory",
    "action_processor",
    "action_queue_poller",
    "action_validator",
    "action_template_validator",
    "action_definition_manager",
    "action_metadata",
    "action_suggestion_service",
    "action_submission_types",
]
