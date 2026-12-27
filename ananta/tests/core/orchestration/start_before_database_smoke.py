"""A plugin can end a start before anything touches the database.

The real start sequence and the real runner, with stand-in steps around the step
``check_start_before_database``.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from ananta.core.orchestration import startup_sequence as startup

_STEP = "check_start_before_database"
_DATABASE_STEPS = ("inject_state_vault_service", "start_state_plugin", "initialize_schemas")


class _Ends:
    """A plugin whose hook ends the start."""

    def check_start_before_database(self) -> None:
        raise SystemExit(0)


class _Silent:
    """A plugin without the hook."""


def _step(name: str) -> startup.StartupStep:
    steps = [step for step in startup.STARTUP_SEQUENCE if step.name == name]
    if len(steps) != 1:
        msg = f"the start sequence holds {len(steps)} steps named {name}"
        raise AssertionError(msg)
    return steps[0]


def _run(plugin: object) -> tuple[list[str], int | str | None]:
    """The stand-in steps that ran around the real step, and the exit code."""
    ran: list[str] = []

    def stand_in(name: str) -> Callable[[Any], None]:
        return lambda _orch: ran.append(name)

    sequence = [
        startup.StartupStep("init_plugin_manager", stand_in("init_plugin_manager"), []),
        _step(_STEP),
        startup.StartupStep("start_state_plugin", stand_in("start_state_plugin"), [_STEP]),
    ]
    orch = SimpleNamespace(plugin_manager=SimpleNamespace(plugins={"stand_in": plugin}))
    try:
        startup.StartupSequenceRunner(sequence).run(orch)
    except SystemExit as exc:
        return ran, exc.code
    return ran, None


def _case_the_sequence_holds_the_step_before_the_database() -> None:
    names = [step.name for step in startup.STARTUP_SEQUENCE]
    _step(_STEP)
    for later in _DATABASE_STEPS:
        assert names.index(_STEP) < names.index(later), f"{_STEP} does not stand before {later}"
    assert _STEP in _step("load_service_bindings").dependencies, "load_service_bindings does not depend on the step"


def _case_a_hook_that_exits_ends_the_start() -> None:
    ran, code = _run(_Ends())
    assert (ran, code) == (["init_plugin_manager"], 0), f"ran={ran} code={code}"


def _case_a_plugin_without_the_hook_is_passed_over() -> None:
    ran, code = _run(_Silent())
    assert (ran, code) == (["init_plugin_manager", "start_state_plugin"], None), f"ran={ran} code={code}"


_CASES: tuple[Callable[[], None], ...] = (
    _case_the_sequence_holds_the_step_before_the_database,
    _case_a_hook_that_exits_ends_the_start,
    _case_a_plugin_without_the_hook_is_passed_over,
)


def main() -> int:
    failures = 0
    for case in _CASES:
        try:
            case()
        except AssertionError as exc:
            failures += 1
            print(f"{case.__name__}: FAIL {exc}")
        else:
            print(f"{case.__name__}: PASS")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
