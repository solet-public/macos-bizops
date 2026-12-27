from dataclasses import dataclass
from typing import Any


@dataclass
class SetupResult:
    """Result of a database setup operation.

    Used by start_build wizard to test connections and create databases
    before the plugin is initialized.
    """

    success: bool
    message: str
    details: dict[str, Any]
