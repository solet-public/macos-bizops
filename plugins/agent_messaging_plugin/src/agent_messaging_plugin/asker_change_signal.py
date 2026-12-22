"""A process-local change token for each exact asker name."""

from __future__ import annotations

from threading import Condition
from time import monotonic
from typing import TypedDict, TypeGuard
from uuid import uuid4


class ChangeToken(TypedDict):
    epoch: str
    counter: int


def is_asker_name(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _require_token(token: object) -> None:
    if not isinstance(token, dict) or token.keys() != {"epoch", "counter"}:
        raise ValueError("change token must contain epoch and counter")
    epoch: object = token["epoch"]
    counter: object = token["counter"]
    if not isinstance(epoch, str) or not epoch.strip() or type(counter) is not int or counter < 0:
        raise ValueError("change token requires a nonblank epoch and a nonnegative integer counter")


class AskerChangeSignal:
    """Track changed askers for the lifetime of this process."""

    def __init__(self) -> None:
        self._epoch = uuid4().hex
        self._counters: dict[str, int] = {}
        self._refused: dict[str, tuple[str, int]] = {}
        self._freed_through: dict[str, int] = {}
        self._condition = Condition()

    def mark_changed(self, asker: object) -> None:
        """Notify after a successful write. Legacy rows may have no asker."""
        if is_asker_name(asker):
            with self._condition:
                self._counters[asker] = self._counters.get(asker, 0) + 1
                self._condition.notify_all()

    def record_refusal(self, asker: str, limit_id: str, revision: int) -> None:
        """Remember the refusal, or wake now if its revision was already freed."""
        if not is_asker_name(asker):
            return
        with self._condition:
            if revision <= self._freed_through.get(limit_id, 0):
                self._refused.pop(asker, None)
                self._counters[asker] = self._counters.get(asker, 0) + 1
                self._condition.notify_all()
            else:
                self._refused[asker] = (limit_id, revision)

    def clear_refusal(self, asker: str) -> None:
        """Forget the last limit refusal after a successful admission."""
        if is_asker_name(asker):
            with self._condition:
                self._refused.pop(asker, None)

    def limit_freed(self, limit_id: str, through_revision: int) -> None:
        """Wake refusals through the replaced or retired revision of this limit."""
        with self._condition:
            if through_revision <= self._freed_through.get(limit_id, 0):
                return
            # Keep the revision for a refusal that read the limit before publication.
            self._freed_through[limit_id] = through_revision
            affected = [asker for asker, (refused_by, revision) in self._refused.items() if refused_by == limit_id and revision <= through_revision]
            for asker in affected:
                self._counters[asker] = self._counters.get(asker, 0) + 1
                del self._refused[asker]
            if affected:
                self._condition.notify_all()

    def _token(self, asker: str) -> ChangeToken:
        return {"epoch": self._epoch, "counter": self._counters.get(asker, 0)}

    def read_token(self, asker: str) -> ChangeToken:
        """Read a snapshot without registering an unseen asker."""
        if not is_asker_name(asker):
            raise ValueError("asker must be a nonblank string")
        with self._condition:
            return self._token(asker)

    def wait_for_change(self, asker: str, last_token: ChangeToken, timeout_s: float) -> ChangeToken:
        """Return the current token on a change or when the hold expires."""
        if not is_asker_name(asker):
            raise ValueError("asker must be a nonblank string")
        _require_token(last_token)
        if type(timeout_s) not in (int, float) or not 0 <= timeout_s <= 25:
            raise ValueError("timeout_s must be a number from 0 through 25")
        deadline = monotonic() + timeout_s
        with self._condition:
            while (current := self._token(asker)) == last_token:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(remaining)
            return current


asker_change_signal = AskerChangeSignal()
