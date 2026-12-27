import logging
from typing import TypeVar

from ananta.constants import STATE_VERSION

logger = logging.getLogger(__name__)

StateDict = dict[str, object]
T = TypeVar("T", bound=StateDict)


class StateManager[T: StateDict]:
    STATE_VERSION = STATE_VERSION

    def __init__(self) -> None:
        self._current_state: T | None = None
        self._in_memory_state: T | None = None
        # FAIL-FAST: Always use in-memory state to avoid circular dependencies

    def load_sync(self) -> T:
        # FAIL-FAST: Orchestrator StateManager ALWAYS uses in-memory state to avoid circular dependencies
        if self._in_memory_state is None:
            # Create initial state - mypy knows this satisfies StateDict constraints
            initial_state: StateDict = {"_version": self.STATE_VERSION, "actions": []}
            # We know T is bound to StateDict, so this is safe
            self._in_memory_state = initial_state  # type: ignore[assignment]
            logger.debug("Created new in-memory orchestrator state")
        self._current_state = self._in_memory_state
        # At this point _in_memory_state is not None, so we can safely return it
        assert self._in_memory_state is not None
        return self._in_memory_state

    async def load(self) -> T:
        # FAIL-FAST: Orchestrator StateManager ALWAYS uses in-memory state to avoid circular dependencies
        if self._in_memory_state is None:
            # Create initial state - mypy knows this satisfies StateDict constraints
            initial_state: StateDict = {"_version": self.STATE_VERSION, "actions": []}
            # We know T is bound to StateDict, so this is safe
            self._in_memory_state = initial_state  # type: ignore[assignment]
            logger.debug("Created new in-memory orchestrator state")
        self._current_state = self._in_memory_state
        # At this point _in_memory_state is not None, so we can safely return it
        assert self._in_memory_state is not None
        return self._in_memory_state

    async def save(self, state: T) -> None:
        # FAIL-FAST: Orchestrator StateManager uses ONLY in-memory state to avoid circular dependencies
        self._in_memory_state = state
        self._current_state = state
        return
