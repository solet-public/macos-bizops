"""
Process Registry Package

Manages the registration, introspection, and lifecycle of process definitions
that can be executed through the action system.

This package provides:
- Process registration and discovery
- Process schema validation
- Process introspection and metadata
- Registry building and management
- Process key resolution

Modules:
- builder: Registry construction from plugins
- introspector: Process metadata and capability querying
- schema: Process definition schemas
- util: Registry utilities
- validation_manager: Process validation management
"""

__all__ = [
    "builder",
    "introspector",
    "schema",
    "util",
    "validation_manager",
    # Builder collaborators (Step 9.A decomposition)
    "invocation_schema_generator",
    "kb_overlay_loader",
    "plugin_process_scanner",
    "plugin_registration_validator",
    "service_interface_metadata_generator",
    "service_interface_scanner",
]
