#!/usr/bin/env python3
"""A solet's hooks plugin that Claude lists as enabled but did not load.

Under a company policy that allows only some marketplaces, `claude plugin list
--json` keeps the solet's own copy ``enabled`` and adds ``errors``.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from existing_install_operations_smoke import (  # noqa: E402
    _CACHE_REFRESH,
    _CONFIGURED_PLUGIN,
    _REHOSTED_PLUGIN,
    _check,
    _publish_approved_fixture_receipt,
    _rehosted_fixture,
    _request,
)
from github_midwife_plugin.setup_adapter import dispatch_request  # noqa: E402
from github_midwife_plugin.setup_plugin_operations import receipt_path  # noqa: E402
from installation_hook_ownership_smoke import check_rehosted_receipt_root, copy_cache_hooks, write_cache_registry  # noqa: E402
from solet_manager.coordination_receipt_repair import _repair  # noqa: E402
from solet_manager.models import CheckpointStatus  # noqa: E402


def _check_failed_owner(target: Path, runtime: Any, alternate: Path) -> None:
    blocked = runtime.claude_plugins[0]
    runtime.claude_plugins = [{"id": _REHOSTED_PLUGIN, "enabled": True, "installPath": str(alternate), "errors": ["Hook load failed"]}]
    runtime.commands.clear()
    for phase, status in (("probe", "verified"), ("apply", "applied")):
        response = cast(dict[str, Any], dispatch_request(_request(target, _CACHE_REFRESH, phase=phase), runtime))
        evidence = next(row["observed"] for row in response["evidence"] if row["id"] == "cache.coordination_hooks")
        _check(response["checkpoint_status"] == status and "load_error=Hook load failed" in evidence, str(response))
        check_rehosted_receipt_root(target, alternate, _check)
    _check(all(argv[1:3] != ("plugin", "marketplace") for argv in runtime.commands), "No marketplace registration")
    blocked["enabled"] = False
    runtime.claude_plugins.insert(0, blocked)
    repair = _request(target, _CACHE_REFRESH, inputs={"receipt_only": True})
    preview = dispatch_request(repair, runtime)
    selection = SimpleNamespace(record=SimpleNamespace(name=repair.name), journal=None)
    operation = SimpleNamespace(checkpoint_status=CheckpointStatus(preview["checkpoint_status"]), evidence=preview["evidence"], planned_actions=())
    binding = SimpleNamespace(selection=selection, context=SimpleNamespace(registry=SimpleNamespace(target=target)), invoke=lambda _: operation)
    answer = _repair(cast(Any, binding), apply=False, approved=None)
    _check(answer.status == "already_current", str(answer))
    for phase, status in (("probe", "verified"), ("apply", "applied")):
        for inputs in (None, {"receipt_only": True}):
            response = dispatch_request(_request(target, _CACHE_REFRESH, phase=phase, inputs=inputs), runtime)
            _check(response["checkpoint_status"] == status, str(response))
            check_rehosted_receipt_root(target, alternate, _check)
    blocked["enabled"] = True


def _check_unowned_failure(target: Path, runtime: Any, disabled: bool) -> None:
    receipt = receipt_path(target / "profile")
    before = receipt.read_bytes() if receipt.exists() else None
    if disabled:
        runtime.claude_plugins[0]["enabled"] = False
    else:
        runtime.claude_plugins.pop(0)
    runtime.commands.clear()
    for phase, status in (("probe", "verified"), ("apply", "applied")):
        response = dispatch_request(_request(target, _CACHE_REFRESH, phase=phase), runtime)
        _check(response["checkpoint_status"] == status and "Hook load failed" in str(response), str(response))
    repair = dispatch_request(_request(target, _CACHE_REFRESH, inputs={"receipt_only": True}), runtime)
    _check(repair["checkpoint_status"] == "blocked", str(repair))
    _check((receipt.read_bytes() if receipt.exists() else None) == before, "preserve receipt state")
    _check(all(argv[1:3] == ("plugin", "list") for argv in runtime.commands if argv[1] == "plugin"), "only list plugins")


def _check_blocked_configured_copy(root: Path) -> None:
    """Claude keeps a copy it refused to load ``enabled`` and adds ``errors``."""
    target, runtime, alternate = _rehosted_fixture(root)
    configured = alternate.with_name("configured")
    (configured / "hooks").mkdir(parents=True)
    copy_cache_hooks(target, configured)
    write_cache_registry(runtime, {_CONFIGURED_PLUGIN: configured, _REHOSTED_PLUGIN: alternate})
    runtime.claude_plugins[0] = {"id": _CONFIGURED_PLUGIN, "enabled": True, "installPath": str(configured), "errors": ["Marketplace 'iris' is not in the allowed marketplace list"]}
    runtime.claude_plugins[0]["errorDetails"] = [{"type": "marketplace-blocked-by-policy"}]
    error = _publish_approved_fixture_receipt(target, runtime)
    _check(error is None, f"T6 publishes the loaded copy when the configured one failed to load: {error}")
    check_rehosted_receipt_root(target, alternate, _check)
    _check_failed_owner(target, runtime, alternate)
    # No loaded copy: the configured one keeps the receipt, the update is not blocked, and the error is said.
    runtime.claude_plugins = [runtime.claude_plugins[0], {"id": _REHOSTED_PLUGIN, "enabled": True, "installPath": str(alternate), "errors": ["Hook load failed"]}]
    applied = cast(dict[str, Any], dispatch_request(_request(target, _CACHE_REFRESH, phase="apply"), runtime))
    _check(applied["checkpoint_status"] == "applied", f"T6 no loaded copy does not block the update: {applied['repair']}")
    check_rehosted_receipt_root(target, configured, _check)
    probe = cast(dict[str, Any], dispatch_request(_request(target, _CACHE_REFRESH, purpose="post_apply"), runtime))
    observed = next(row["observed"] for row in probe["evidence"] if row["id"] == "cache.coordination_hooks")
    _check(probe["checkpoint_status"] == "verified" and "load_error=Marketplace 'iris' is not in the allowed marketplace list" in observed, f"T6 the probe names the load error: {observed}")

    (configured / "hooks" / "wake_waiter.py").write_bytes(b"# stale\n")
    runtime.commands.clear()
    preview = cast(dict[str, Any], dispatch_request(_request(target, _CACHE_REFRESH), runtime))
    _check(preview["checkpoint_status"] == "verified", "policy leaves the stale copy in place")
    applied = cast(dict[str, Any], dispatch_request(_request(target, _CACHE_REFRESH, phase="apply"), runtime))
    _check(applied["checkpoint_status"] in {"applied", "verified"}, "policy permits update")
    _check(all(argv[1:3] not in {("plugin", "install"), ("plugin", "uninstall"), ("plugin", "marketplace")} for argv in runtime.commands), "no blocked plugin mutations")
    _check(any("diff_empty=false" in str(row) and "load_error=" in str(row) for row in applied["evidence"]), "stale evidence")
    _check_with_and_without_receipt(target, runtime)
    runtime.claude_plugins[0]["errorDetails"] = [{"type": "marketplace-load-failed"}]
    dispatch_request(_request(target, _CACHE_REFRESH, phase="apply"), runtime)
    _check([argv[2] for argv in runtime.commands if argv[1:3] in {("plugin", "install"), ("plugin", "uninstall")}] == ["uninstall", "install"], "repair other errors")


def _check_with_and_without_receipt(target: Path, runtime: Any) -> None:
    for current in (True, False):
        if not current:
            receipt_path(target / "profile").unlink()
        for disabled in (True, False):
            original = [dict(row) for row in runtime.claude_plugins]
            _check_unowned_failure(target, runtime, disabled)
            runtime.claude_plugins = original


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        _check_blocked_configured_copy(Path(temporary).resolve())
    print("blocked_plugin_copy_smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
