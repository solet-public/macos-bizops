"""Hermetic no-op and mutation-closure gate for dependency provisioners."""

from __future__ import annotations

# ruff: noqa: E402
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[3]
_PLUGIN_SRC = _ROOT / "plugins/github_midwife_plugin/src"
_MANAGER_SRC = _ROOT / "solet_cli/src"
for _path in (_PLUGIN_SRC, _MANAGER_SRC, _ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from github_midwife_plugin.profile_install import install_profile_allowlist
from github_midwife_plugin.setup_adapter_runtime import (
    HOMEBREW_GUARD_ENV,
    CommandOutcome,
    HomebrewAcquisition,
    SystemRuntime,
    homebrew_install_plan_error,
)
from solet_manager.adapters import _homebrew_environment, _homebrew_install_plan_allowed

from bootstrap_adapter.homebrew import (
    HomebrewInstallError,
    _inspect_homebrew_plan,
    homebrew_guard_environment,
    run_homebrew_install_required,
)
from bootstrap_adapter.models import AdapterRuntime, PostgresObservation
from bootstrap_adapter.postgres import postgres_install_actions
from bootstrap_adapter.routes import _homebrew_failure_result


def _check(condition: object, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _seed_compliant_profile(target: Path) -> None:
    venv_python = target / ".venv/bin/python3"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("fixture", encoding="utf-8")
    site_packages = target / ".venv/lib/python3.13/site-packages"
    for backend in ("pip", "setuptools", "wheel"):
        (site_packages / backend).mkdir(parents=True)
    for relative, name in (
        ("ananta", "ananta"),
        ("plugins/github_midwife_plugin", "github_midwife_plugin"),
        ("plugins/example_plugin", "example_plugin"),
    ):
        package = target / relative
        package.mkdir(parents=True)
        (package / "pyproject.toml").write_text(f"[project]\nname = '{name}'\n", encoding="utf-8")
        dist_info = site_packages / f"{name}-1.0.dist-info"
        dist_info.mkdir(parents=True)
        (dist_info / "direct_url.json").write_text(
            json.dumps({"url": package.resolve().as_uri(), "dir_info": {"editable": True}}),
            encoding="utf-8",
        )


class _RecordingRuntime:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def run(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        stdout = "Would install 1 formula:\npgvector\n" if "--dry-run" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout, "")


# Homebrew 7.0.22 dry-run output (uev_5055657ab8ee4519965a7ad0175ed558). The dependency block of llama.cpp uses the same column layout.
_REAL_POSTGRES = """==> Would install 1 formula:
postgresql@17 17.12 (20.5MB)
==> Downloading https://ghcr.io/v2/homebrew/core/postgresql/17/manifests/sha256:0bbfc297
Already downloaded: /Users/admin/Library/Caches/Homebrew/downloads/0b56.bottle_manifest.json
==> Would install 3 dependencies for postgresql@17:
icu4c@79   79.1
openssl@4  4.1.1
krb5       1.22.5
==> Would upgrade 3 dependencies for postgresql@17:
lz4   1.10.0  -> 1.11.1
xz    5.8.4   -> 5.8.5
zstd  1.5.7_1 -> 1.6.0
"""
_REAL_LLAMA_CPP = """==> Would install 1 formula:
llama.cpp 1.2.0 (9MB)
==> Would install 2 dependencies for llama.cpp:
libomp  21.1.8
ggml    0.15.1
"""
_REAL_PGVECTOR = """==> Would install 1 formula:
pgvector 1.0.0 (178.4KB)
"""
# (formula, plan, dependency names from brew deps)
_REAL_PLANS = (
    ("postgresql@17", _REAL_POSTGRES, ("icu4c@79", "openssl@4", "krb5", "lz4", "xz", "zstd")),
    ("llama.cpp", _REAL_LLAMA_CPP, ("libomp", "ggml")),
    ("pgvector", _REAL_PGVECTOR, ()),
)
_STDERR_WARNING = "Warning: `$HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK` is set: not checking for outdated\ndependents or dependents with broken linkage!\n"


def _layout_variants(plan: str) -> dict[str, str]:
    """The same plan as Homebrew might print it next time."""

    suffixes = ("(20.5MB)", "(9MB)", "(178.4KB)")
    other = bare = plan
    for suffix in suffixes:
        other = other.replace(suffix, "[bottle, 1.2 GB]")
        bare = bare.replace(f" {suffix}", "")
    extra = plan + "==> Summary\nDownload size: 40MB\nHide these hints with `HOMEBREW_NO_ENV_HINTS=1` (see `man brew`).\n"
    return {"real": plan, "other_suffix": other, "no_suffix": bare, "extra_lines": extra}


class ThreeReadersTests(unittest.TestCase):
    """All three readers judge package names and announced actions, not line layout."""

    def readers(self, name: str, plan: str, dependencies: tuple[str, ...] = ()) -> dict[str, bool]:
        allowed = {
            "bootstrap": _inspect_homebrew_plan(
                f"{plan}\n{_STDERR_WARNING}",
                kind="formula",
                package=name,
                reviewed_dependencies=frozenset(dependencies),
            ).exact
        }
        # The other two read no dependency block: no acquisition they are given declares one.
        if re.search(r"Would install \d+ dependenc", plan) is None:
            outcome = CommandOutcome(0, False, 1, plan, _STDERR_WARNING)
            allowed["setup"] = homebrew_install_plan_error(outcome, name) is None
            allowed["manager"] = _homebrew_install_plan_allowed(f"{plan}\n{_STDERR_WARNING}", name)
        return allowed

    def test_real_plans_and_other_layouts_pass(self) -> None:
        for name, plan, dependencies in _REAL_PLANS:
            for variant, text in _layout_variants(plan).items():
                with self.subTest(name=name, variant=variant):
                    allowed = self.readers(name, text, dependencies)
                    self.assertEqual(allowed, dict.fromkeys(allowed, True))

    def test_every_protection_still_refuses(self) -> None:
        upgrade = "==> Would upgrade 1 dependency for pgvector:\nxz    5.8.4   -> 5.8.5\n"
        plan = _REAL_PGVECTOR + upgrade
        self.assertEqual(
            self.readers("pgvector", plan, ("xz",)),
            {"bootstrap": True, "setup": True, "manager": True},
        )
        refused = {
            "unapproved_package": plan.replace("pgvector 1.0.0", "unrelated 1.0.0"),
            "unapproved_extra_item": plan.replace("(178.4KB)\n", "(178.4KB)\nunrelated 1.0 (1MB)\n"),
            "count_above_names": plan.replace("install 1 formula", "install 2 formulae"),
            "upgrade_count_mismatch": plan.replace("upgrade 1 dependency", "upgrade 2 dependencies"),
            "upgrade_foreign_parent": plan.replace("for pgvector", "for unrelated"),
            "upgrade_not_a_dependency": plan + "==> Would upgrade 1 formula:\nunrelated 1.0 -> 2.0\n",
            "removal": plan + "==> Would remove: /opt/homebrew/Cellar/unrelated/1.0\n",
            "uninstall": plan + "==> Would uninstall 1 formula:\nunrelated\n",
            "unknown_would": plan + "This would replace unrelated\n",
            "cleanup": plan + "==> Would run `brew cleanup` which has not been run in the last 30 days\n",
            "control_character": plan.replace("(178.4KB)", "(178.4KB)\x1b[0m"),
            "cut_off": "==> Would install 1 formula:\n",
        }
        for case, text in refused.items():
            with self.subTest(case=case):
                allowed = self.readers("pgvector", text, ("xz",))
                self.assertEqual(allowed, dict.fromkeys(allowed, False))
        truncated = CommandOutcome(0, False, 1, _REAL_PGVECTOR, "", stdout_truncated=True, stdout_bytes=10_000)
        self.assertIsNotNone(homebrew_install_plan_error(truncated, "pgvector"))

    def test_unapproved_dependency_and_upgrade_names_refuse(self) -> None:
        name, plan, dependencies = _REAL_PLANS[0]
        for unapproved in ("krb5", "xz"):
            with self.subTest(unapproved=unapproved):
                reviewed = tuple(item for item in dependencies if item != unapproved)
                self.assertFalse(
                    _inspect_homebrew_plan(
                        plan,
                        kind="formula",
                        package=name,
                        reviewed_dependencies=frozenset(reviewed),
                    ).exact
                )

    def test_pgvector_owner_guidance(self) -> None:
        upgrade = "==> Would upgrade 1 formula:\npgvector 0.8.6 -> 1.0.0 (178.4KB)\n"
        linked = "Error: pgvector 0.8.6 is already installed\nTo upgrade to 1.0.0, run:\n  brew upgrade pgvector\n"
        downloads = "==> Downloading https://ghcr.io/v2/homebrew/core/pgvector/manifests/sha256:6d2884bc\nAlready downloaded: /Users/admin/Library/Caches/Homebrew/downloads/1fd4db78--pgvector-1.0.0.bottle_manifest.json\n"
        for stdout, stderr, specific in (
            (upgrade + downloads, "", True),
            (upgrade + downloads, _STDERR_WARNING.replace("!", "."), True),
            (downloads + upgrade, "", True),
            (upgrade.replace("\npgvector", "\n" + downloads + "pgvector"), "", True),
            (downloads, linked, True),
            (upgrade + downloads + "unexpected\n", "", False),
            (upgrade, downloads + "unexpected\n", False),
            (upgrade, "", True),
            (upgrade.replace("0.8.6 -> 1.0.0", "0.8.6_1 -> 1.0.0_2"), "", True),
            ("", linked.replace("0.8.6", "0.8.6_1").replace("1.0.0", "1.0.0_2"), True),
            ("", linked, True),
            (upgrade.replace("pgvector", "xz"), "", False),
            (upgrade + "xz\n", "", False),
            (upgrade, "Would remove xz", False),
            (upgrade.splitlines()[0], "", False),
        ):
            calls: list[list[str]] = []

            def run(
                command: list[str],
                *,
                calls: list[list[str]] = calls,
                stdout: str = stdout,
                stderr: str = stderr,
                **_kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                calls.append(command)
                if "--dry-run" in command:
                    return subprocess.CompletedProcess(command, 0, stdout, stderr)
                return subprocess.CompletedProcess(command, 0, "pgvector 0.8.6", "")

            runtime = AdapterRuntime(
                run=run,
                which=lambda _name: "/fixture/brew",
                now=lambda: datetime(2026, 11, 7, tzinfo=UTC),
                name="fixture",
                target=Path("/fixture"),
            )
            with (
                self.subTest(stdout=stdout, stderr=stderr),
                self.assertRaises(HomebrewInstallError) as caught,
            ):
                run_homebrew_install_required(runtime, "/fixture/brew", "pgvector", "pgvector")
            self.assertEqual([cmd[1] for cmd in calls], ["install", "list"])
            self.assertEqual(caught.exception.stderr, stderr)
            failed = _homebrew_failure_result(
                {
                    "operation_id": "install_postgresql",
                    "phase": "apply",
                    "probe_purpose": None,
                    "request_id": "00000000-0000-0000-0000-000000000000",
                    "name": "fixture",
                },
                error_kind="postgres_install_failed",
                evidence_items=[],
                repair="Inspect state",
                error=caught.exception,
            )
            repair = str(failed["repair"])
            self.assertEqual("brew upgrade pgvector" in repair, specific)
            self.assertIn("resume" if specific else "review", repair.lower())

    def test_failed_install_guidance(self) -> None:
        def failed_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[1] == "list":
                return subprocess.CompletedProcess(command, 0, "", "")
            if "--dry-run" in command:
                return subprocess.CompletedProcess(command, 0, _REAL_PGVECTOR, "")
            self.assertEqual(command[1:], ["install", "pgvector"])
            return subprocess.CompletedProcess(command, 1, "", "install failed")

        with self.assertRaises(HomebrewInstallError) as install_failure:
            run_homebrew_install_required(
                AdapterRuntime(
                    run=failed_run,
                    which=lambda _name: "/fixture/brew",
                    now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
                    name="fixture",
                    target=Path("/fixture"),
                ),
                "/fixture/brew",
                "pgvector",
                "pgvector",
            )
        failed = _homebrew_failure_result(
            {
                "operation_id": "install_postgresql",
                "phase": "apply",
                "probe_purpose": None,
                "request_id": "00000000-0000-0000-0000-000000000000",
                "name": "fixture",
            },
            error_kind="postgres_install_failed",
            evidence_items=[],
            repair="Inspect state",
            error=install_failure.exception,
        )
        self.assertNotIn("Review the Homebrew dry run", str(failed["repair"]))

    def test_split_homebrew_receipts(self) -> None:
        for name, item, dependencies in (
            ("postgresql@17", "17.11 (20.1MB)", "krb5 1.22.2"),
            ("postgresql@18", "18.6 (20.8MB)", "krb5 1.22.2"),
            ("pgvector", "0.8.6 (153.7KB)", ""),
            ("llama.cpp", "0.4.1 (7.7MB)", "libomp  23.1.1\nggml    0.24.0"),
        ):
            plan = f"==> Would install 1 formula:\n{name} {item}\n"
            if dependencies:
                header = "1 dependency" if dependencies.startswith("krb5") else "2 dependencies"
                plan += f"==> Would install {header} for {name}:\n{dependencies}\n"
            for warning in (
                _STDERR_WARNING,
                _STDERR_WARNING.replace("!", "."),
                "",
                "another informational sentence",
            ):
                calls: list[list[str]] = []

                def run(
                    command: list[str],
                    *,
                    calls: list[list[str]] = calls,
                    name: str = name,
                    dependencies: str = dependencies,
                    plan: str = plan,
                    warning: str = warning,
                    **kwargs: object,
                ) -> subprocess.CompletedProcess[str]:
                    calls.append(command)
                    if "--dry-run" in command:
                        return subprocess.CompletedProcess(command, 0, plan, warning)
                    if command[1] == "deps":
                        return subprocess.CompletedProcess(
                            command,
                            0,
                            "\n".join(row.split()[0] for row in dependencies.splitlines()),
                            "",
                        )
                    self.assertEqual(command[1:], ["install", name])
                    return subprocess.CompletedProcess(command, 0, "installed", "")

                runtime = AdapterRuntime(
                    run=run,
                    which=lambda _name: "/fixture/brew",
                    now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
                    name="fixture",
                    target=Path("/fixture"),
                )
                with self.subTest(name=name, warning=warning):
                    outcome = run_homebrew_install_required(runtime, "/fixture/brew", name, name)
                    self.assertEqual(outcome.advisory_lines, tuple(warning.splitlines()))
                    self.assertEqual(calls.count(["/fixture/brew", "install", name]), 1)
                    self.assertEqual(homebrew_guard_environment()["HOMEBREW_NO_ENV_HINTS"], "1")

    def test_unknown_lines_are_returned_as_advisories(self) -> None:
        def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                command,
                0,
                _REAL_PGVECTOR + "Upgrading readline\nOther pending operation\n" if "--dry-run" in command else "installed",
                "",
            )

        runtime = AdapterRuntime(
            run=run,
            which=lambda _name: "/fixture/brew",
            now=lambda: datetime(2026, 12, 22, tzinfo=UTC),
            name="fixture",
            target=Path("/fixture"),
        )
        outcome = run_homebrew_install_required(runtime, "/fixture/brew", "pgvector", "pgvector")
        self.assertEqual(outcome.advisory_lines, ("Upgrading readline", "Other pending operation"))

    def test_the_other_two_readers_suppress_implicit_cleanup(self) -> None:
        self.assertEqual(
            SystemRuntime(home=Path("/fixture"))._environment(None)["HOMEBREW_NO_INSTALL_CLEANUP"],
            "1",
        )  # noqa: SLF001
        self.assertEqual(_homebrew_environment()["HOMEBREW_NO_INSTALL_CLEANUP"], "1")


def main() -> int:
    with (
        patch.dict(
            os.environ,
            {
                "HOME": "/operator/home",
                "PATH": "/operator/bin",
                "HOMEBREW_COLOR": "1",
                "HOMEBREW_CUSTOM_POLICY": "retained",
            },
            clear=True,
        ),
        patch(
            "bootstrap_adapter.homebrew.pwd.getpwuid",
            return_value=SimpleNamespace(pw_dir="/target/account"),
        ),
    ):
        guard_environment = homebrew_guard_environment()
    _check(
        guard_environment
        == {
            "HOMEBREW_CUSTOM_POLICY": "retained",
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_NO_COLOR": "1",
            "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1",
            "HOMEBREW_NO_INSTALL_UPGRADE": "1",
            "HOMEBREW_NO_INSTALL_CLEANUP": "1",
            "HOMEBREW_NO_ENV_HINTS": "1",
            "HOME": "/target/account",
        },
        "bootstrap Brew guard pins target HOME and no-color policy without ambient PATH or color",
    )

    with patch.dict(os.environ, {"HOMEBREW_CUSTOM_POLICY": "retained"}, clear=False):
        environment = SystemRuntime(home=Path("/fixture/home"))._environment(None)  # noqa: SLF001
    _check(environment["HOMEBREW_CUSTOM_POLICY"] == "retained", "ambient Homebrew policy survives")
    _check(
        all(environment[key] == value for key, value in HOMEBREW_GUARD_ENV.items()),
        "all Brew guards are exact",
    )

    allowed = CommandOutcome(0, False, 1, "Would install 1 formula:\ntmux\n", "")
    hidden_upgrade = CommandOutcome(
        0,
        False,
        1,
        "Would install 1 formula:\ntmux\nWould upgrade 1 dependency:\npython@3.13\n",
        "",
    )
    _check(homebrew_install_plan_error(allowed, "tmux") is None, "exact dry-run is allowed")
    _check(
        homebrew_install_plan_error(hidden_upgrade, "tmux") is not None,
        "named hidden upgrade fails closed",
    )
    _check(_homebrew_install_plan_allowed(allowed.stdout, "tmux"), "manager accepts exact dry-run")
    _check(
        not _homebrew_install_plan_allowed(hidden_upgrade.stdout, "tmux"),
        "manager rejects hidden upgrade",
    )

    counted_upgrade = CommandOutcome(
        0,
        False,
        1,
        "Would install 1 formula:\ntmux\nWould upgrade 2 dependencies for tmux:\nreadline\nxz\n",
        "",
    )
    mismatched_upgrade = CommandOutcome(
        0,
        False,
        1,
        "Would install 1 formula:\ntmux\nWould upgrade 2 dependencies for tmux:\nreadline\n",
        "",
    )
    foreign_upgrade = CommandOutcome(
        0,
        False,
        1,
        "Would install 1 formula:\ntmux\nWould upgrade 1 dependency for python@3.13:\nreadline\n",
        "",
    )
    _check(
        homebrew_install_plan_error(counted_upgrade, "tmux") is None,
        "counted dependency upgrade is allowed",
    )
    _check(
        _homebrew_install_plan_allowed(counted_upgrade.stdout, "tmux"),
        "manager accepts counted dependency upgrade",
    )
    for label, refused in (
        ("count-mismatched", mismatched_upgrade),
        ("foreign-parent", foreign_upgrade),
    ):
        _check(
            homebrew_install_plan_error(refused, "tmux") is not None,
            f"{label} upgrade fails closed",
        )
        _check(
            not _homebrew_install_plan_allowed(refused.stdout, "tmux"),
            f"manager rejects {label} upgrade",
        )

    sf_acquisition = HomebrewAcquisition("formula", "sf", ("node",))
    sf_closure = CommandOutcome(0, False, 1, "Would install 2 formulae:\nnode\nsf\n", "")
    sf_extra = CommandOutcome(0, False, 1, "Would install 3 formulae:\nnode\npython@3.13\nsf\n", "")
    claude_cask = CommandOutcome(0, False, 1, "Would install 1 cask:\nclaude-code\n", "")
    codex_cask = CommandOutcome(0, False, 1, "Would install 1 cask:\ncodex\n", "")
    _check(
        homebrew_install_plan_error(sf_closure, sf_acquisition) is None,
        "declared sf Node closure is allowed",
    )
    _check(
        homebrew_install_plan_error(sf_closure, "sf") is not None,
        "undeclared sf dependency fails closed",
    )
    _check(
        homebrew_install_plan_error(sf_extra, sf_acquisition) is not None,
        "undeclared formula in closure fails closed",
    )
    _check(
        homebrew_install_plan_error(claude_cask, HomebrewAcquisition("cask", "claude-code")) is None,
        "declared cask is allowed",
    )
    _check(
        homebrew_install_plan_error(codex_cask, HomebrewAcquisition("cask", "codex")) is None,
        "dependency-free Codex cask is allowed; Node remains a separate declared operation",
    )
    _check(
        homebrew_install_plan_error(claude_cask, HomebrewAcquisition("formula", "claude-code")) is not None,
        "package kind mismatch fails closed",
    )
    _check(
        _homebrew_install_plan_allowed(sf_closure.stdout, "sf", approved_closure=("node",)),
        "manager accepts declared sf Node closure",
    )
    _check(
        not _homebrew_install_plan_allowed(sf_closure.stdout, "sf"),
        "manager rejects undeclared closure",
    )

    recording_runtime = _RecordingRuntime()
    run_homebrew_install_required(recording_runtime, "/fixture/brew", "pgvector", "pgvector install")  # type: ignore[arg-type]
    _check(len(recording_runtime.calls) == 2, "Brew dry-run precedes its only mutation")
    for _command, kwargs in recording_runtime.calls:
        command_environment = kwargs["env"]
        assert isinstance(command_environment, dict)
        _check(
            all(command_environment[key] == value for key, value in HOMEBREW_GUARD_ENV.items()),
            "bootstrap Brew calls receive the exact guard environment",
        )

    stopped_with_pgvector = PostgresObservation(True, "/fixture/brew", True, True, 17, False, None)
    _check(
        [item["id"] for item in postgres_install_actions(stopped_with_pgvector)] == ["postgres.start_homebrew_service", "postgres.install_pgvector_formula"],
        "stopped PostgreSQL plans pgvector while discovery is unknown, before apply approval",
    )

    with tempfile.TemporaryDirectory() as temporary:
        target = Path(temporary)
        _seed_compliant_profile(target)
        with patch("github_midwife_plugin.profile_install.subprocess.run") as run:
            installed = install_profile_allowlist(venv_dir=target / ".venv", target=target, plugin_allowlist=["example_plugin"])
        _check(installed == [], "compliant Genesis package closure is a no-op")
        _check(run.call_count == 0, "compliant Genesis package closure invokes no pip mutation")
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromTestCase(ThreeReadersTests))
    _check(result.wasSuccessful(), "all three readers judge package names and actions, not line layout")
    print("dependency_provisioning_noop_gate OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
