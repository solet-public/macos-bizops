"""The update preview refuses a plugin registration that would end in two entries (public #107).

Hermetic, on the fake runtime and Git target of ``existing_install_operations_smoke``.
``claude plugin uninstall`` and ``install`` without a scope act on the user
entry, so an entry for one folder survives a reinstall beside the new one and
the receipt publish refuses after the restart.  The preview and the start of the
apply must say so first, name each entry and the command that removes it, and
run no plugin command that changes anything.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

_REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(_REPO / "solet_cli" / "src"), str(_REPO / "solet_setup_contracts" / "src")]
import existing_install_operations_smoke as base  # noqa: E402
from existing_install_operations_smoke import FakeRuntime, _request  # noqa: E402
from github_midwife_plugin.setup_adapter import dispatch_request  # noqa: E402
from github_midwife_plugin.setup_adapter_runtime import CommandOutcome  # noqa: E402
from solet_manager.adapter_validation import public_string  # noqa: E402

_checks = 0
_NAME = base._NAME  # noqa: SLF001
_REF = "existing::runtime.plugin_cache_refresh"
_SELECTOR = f"coordination-hooks@{_NAME}"
_REFUSAL = "claude_plugin_registry_ambiguous"


def _check(condition: object, label: str) -> None:
    global _checks
    _checks += 1
    if not condition:
        raise AssertionError(label)


class _Runtime(FakeRuntime):
    """The operations smoke's runtime, whose ``install`` may leave a chosen registry behind."""

    def __init__(self, home: Path) -> None:
        super().__init__(home)
        self.registry_after_install: list[dict[str, str]] | None = None

    def _claude(self, argv: tuple[str, ...], output_limit: int) -> CommandOutcome:
        if argv[1:3] == ("plugin", "install") and self.registry_after_install is not None:
            _register(self, self.registry_after_install)
        return super()._claude(argv, output_limit)


def _register(runtime: FakeRuntime, entries: list[dict[str, str]]) -> None:
    registry = runtime.home / ".claude/plugins/installed_plugins.json"
    registry.write_text(json.dumps({"plugins": {_SELECTOR: entries}}))


def _folder(runtime: FakeRuntime, version: str) -> Path:
    return runtime.home / ".claude/plugins/cache" / _NAME / "coordination-hooks" / version


def _entry(runtime: FakeRuntime, scope: str, version: str) -> dict[str, str]:
    entry = {"scope": scope, "version": version, "installPath": str(_folder(runtime, version))}
    if scope == "local":
        entry["projectPath"] = str(runtime.home / "old-project")
    return entry


def _fixture(root: Path, *, stale: bool) -> tuple[Path, _Runtime]:
    """Two existing cache folders, settled as create leaves them; ``stale`` makes both need a reinstall."""
    target, _ = base._target(root)  # noqa: SLF001
    runtime = _Runtime(root / "home")
    (target / "profile").mkdir(exist_ok=True)
    (target / ".venv/bin").mkdir(parents=True, exist_ok=True)
    (target / ".venv/bin/python3").write_text("fixture")
    for version in ("0.8.2", "0.9.3"):
        (_folder(runtime, version) / "hooks").mkdir(parents=True)
    _register(runtime, [_entry(runtime, "user", "0.9.3")])
    base._settle_as_create(target, runtime, _folder(runtime, "0.9.3"))  # noqa: SLF001
    base._copy_hooks(target, _folder(runtime, "0.8.2"))  # noqa: SLF001
    if stale:
        for version in ("0.8.2", "0.9.3"):
            (_folder(runtime, version) / "hooks/wake_waiter.py").write_bytes(b"# stale\n")
    runtime.commands.clear()
    return target, runtime


def _dispatch(target: Path, runtime: FakeRuntime, *, phase: str = "probe") -> dict[str, Any]:
    return cast(dict[str, Any], dispatch_request(_request(target, _REF, phase=phase), runtime))


def _changing_commands(runtime: FakeRuntime) -> list[tuple[str, ...]]:
    return [argv for argv in runtime.commands if argv[1:2] == ("plugin",) and argv[2] != "list"]


def _validated(repair: str) -> None:
    """The Manager's own rule for a repair, and no middle cut that could lose a command."""
    public_string(repair, "repair", maximum=2048)
    _check("middle cut" not in repair, f"the repair is whole: {repair}")


def _check_refused(target: Path, runtime: FakeRuntime, label: str, *holds: str) -> None:
    for phase in ("probe", "apply"):
        refused = _dispatch(target, runtime, phase=phase)
        _check((refused["checkpoint_status"], refused["error_kind"]) == ("blocked", _REFUSAL), f"{label} {phase}: {refused['error_kind']} {refused['repair']}")
        _check(refused["planned_actions"] == [] and not _changing_commands(runtime), f"{label} {phase}: nothing planned or run")
        for text in (*holds, f"claude plugin uninstall {_SELECTOR} --scope local", "~/old-project", f"solet-manager update {_NAME} --dry-run"):
            _check(text in refused["repair"], f"{label} {phase}: the repair holds {text!r}: {refused['repair']}")
        _validated(refused["repair"])


def _check_two_entries(root: Path) -> None:
    target, runtime = _fixture(root, stale=False)
    _register(runtime, [_entry(runtime, "local", "0.8.2"), _entry(runtime, "user", "0.9.3")])
    _check_refused(target, runtime, "(a)", "local 0.8.2", "user 0.9.3", "coordination-hooks/0.8.2", "coordination-hooks/0.9.3")
    _check("--scope user" not in _dispatch(target, runtime)["repair"], "(a): the user entry stays")


def _check_lone_local(root: Path) -> None:
    target, runtime = _fixture(root, stale=True)
    _register(runtime, [_entry(runtime, "local", "0.8.2")])
    _check_refused(target, runtime, "(b)", "local 0.8.2")


def _check_lone_local_disabled(root: Path) -> None:
    target, runtime = _fixture(root, stale=True)
    _register(runtime, [_entry(runtime, "local", "0.8.2")])
    runtime.claude_plugins = [{"id": _SELECTOR, "enabled": False}]
    _check_refused(target, runtime, "(c)", "local 0.8.2")


def _check_replaced_by_user(root: Path) -> None:
    target, runtime = _fixture(root, stale=True)
    _register(runtime, [_entry(runtime, "user", "0.8.2")])
    preview = _dispatch(target, runtime)
    _check([action["id"] for action in preview["planned_actions"]] == ["cache.reinstall", "claude.publish_coordination_receipt"], f"(d): {preview['error_kind']} {preview['repair']}")


def _check_local_current(root: Path) -> None:
    target, runtime = _fixture(root, stale=False)
    _register(runtime, [_entry(runtime, "local", "0.9.3")])
    preview = _dispatch(target, runtime)
    _check((preview["checkpoint_status"], preview["error_kind"]) == ("verified", None), f"(e): {preview['error_kind']} {preview['repair']}")


def _check_second_entry_at_apply(root: Path) -> None:
    target, runtime = _fixture(root, stale=True)
    runtime.registry_after_install = [_entry(runtime, "local", "0.8.2"), _entry(runtime, "user", "0.9.3")]
    _register(runtime, [_entry(runtime, "user", "0.9.3")])
    failed = _dispatch(target, runtime, phase="apply")
    _check((failed["checkpoint_status"], failed["error_kind"]) == ("blocked", "coordination_receipt_invalid"), f"(f): {failed['error_kind']} {failed['repair']}")
    for text in ("local 0.8.2", "user 0.9.3", f"claude plugin uninstall {_SELECTOR} --scope local", f"solet-manager reconcile {_NAME} --dry-run"):
        _check(text in failed["repair"], f"(f): the repair holds {text!r}: {failed['repair']}")
    _validated(failed["repair"])


def _check_rehosted_goes_on(root: Path) -> None:
    target, runtime, _ = base._rehosted_fixture(root)  # noqa: SLF001
    registry = runtime.home / ".claude/plugins/installed_plugins.json"
    plugins = json.loads(registry.read_text())["plugins"]
    for version in ("0.8.2", "0.9.3"):
        (_folder(runtime, version) / "hooks").mkdir(parents=True)
    plugins[_SELECTOR] = [_entry(runtime, "local", "0.8.2"), _entry(runtime, "user", "0.9.3")]
    registry.write_text(json.dumps({"plugins": plugins}))
    preview = _dispatch(target, runtime)
    _check((preview["error_kind"], [action["id"] for action in preview["planned_actions"]]) == (None, ["claude.publish_coordination_receipt"]), f"(g): {preview['error_kind']} {preview['repair']}")


def _check_lone_local_gone(root: Path) -> None:
    target, runtime = _fixture(root, stale=False)
    _register(runtime, [_entry(runtime, "local", "0.7.0")])
    _check_refused(target, runtime, "(h)", "local 0.7.0")


def main() -> int:
    cases = (_check_two_entries, _check_lone_local, _check_lone_local_disabled, _check_replaced_by_user, _check_local_current, _check_second_entry_at_apply, _check_rehosted_goes_on, _check_lone_local_gone)
    failed = 0
    with TemporaryDirectory() as temporary:
        for case in cases:
            try:
                case(Path(temporary).resolve() / case.__name__)
            except AssertionError as exc:
                failed += 1
                print(f"FAIL {case.__name__}: {exc}")
    print(f"plugin_cache_registry_scope_smoke: {_checks} checks, {failed} case(s) failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
