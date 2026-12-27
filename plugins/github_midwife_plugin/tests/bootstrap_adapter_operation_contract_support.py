"""Focused operation-route assertions used by the bootstrap adapter smoke."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any


def check_python_install_route(
    *,
    module: ModuleType,
    root: Path,
    request_factory: Any,
    execute: Any,
    completed: Any,
    check: Any,
    fingerprint: str,
) -> None:
    """Apply must prove the long-lived interpreter selected by the manager."""
    selected = root / "selected-python3.13"
    selected.write_text("fixture")
    request = request_factory(
        root,
        operation_id="install_python_runtime",
        operation_ref="setup::python.install_313",
        phase="apply",
        purpose=None,
        approval=fingerprint,
    )
    calls: list[list[str]] = []

    def runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        if command == [str(selected), "--version"]:
            return completed(stdout="Python 3.13.7\n")
        return completed()

    applied = execute(
        module,
        request,
        runner,
        lambda _name: None,
        base_python=str(selected),
    )
    check(
        applied["checkpoint_status"] == "applied" and [str(selected), "--version"] in calls,
        "Python apply proves the selected long-lived interpreter before reporting applied",
    )
    unselected = execute(module, request, runner, lambda _name: None)
    check(
        unselected["checkpoint_status"] == "blocked" and unselected["error_kind"] == "python_runtime_resolution_required",
        "Python apply cannot claim success without a selected long-lived interpreter",
    )


def check_homebrew_install_route(
    *,
    module: ModuleType,
    root: Path,
    request_factory: Any,
    execute: Any,
    completed: Any,
    check: Any,
    fingerprint: str,
) -> None:
    """The reviewed Homebrew stop is a closed operation with no installer command."""
    request = request_factory(
        root,
        operation_id="request_homebrew_install",
        operation_ref="setup::homebrew.request_install",
    )
    calls: list[list[str]] = []

    def runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        if command[1:] == ["--version"]:
            return completed(1)
        return completed()

    missing = execute(module, request, runner, lambda _name: None)
    check(
        missing["checkpoint_status"] == "awaiting_user" and missing["error_kind"] == "homebrew_missing" and missing["repair"] == "Install Homebrew from its reviewed official distribution path, then resume.",
        "Homebrew operation presents the reviewed human action without a fetched installer",
    )
    check(
        calls
        == [
            ["/opt/homebrew/bin/brew", "--version"],
            ["/usr/local/bin/brew", "--version"],
        ],
        "Homebrew operation only validates standard executable candidates while absent",
    )
    apply = request_factory(
        root,
        operation_id="request_homebrew_install",
        operation_ref="setup::homebrew.request_install",
        phase="apply",
        purpose=None,
        approval=fingerprint,
    )
    apply_missing = execute(module, apply, runner, lambda _name: None)
    check(
        apply_missing["checkpoint_status"] == "awaiting_user" and apply_missing["error_kind"] == "homebrew_missing" and all(command[1:] == ["--version"] for command in calls),
        "Homebrew apply remains a human action instead of executing an installer",
    )
    from bootstrap_adapter import routes

    declared = routes._ROUTES.pop("request_homebrew_install")  # noqa: SLF001
    try:
        unregistered = execute(module, request, runner, lambda _name: None)
    finally:
        routes._ROUTES["request_homebrew_install"] = declared  # noqa: SLF001
    check(
        unregistered["error_kind"] == "adapter_missing",
        "removing the exact Homebrew operation route fails closed",
    )


def check_absolute_homebrew_fallback(
    *,
    module: ModuleType,
    root: Path,
    request_factory: Any,
    execute: Any,
    completed: Any,
    check: Any,
) -> None:
    """An absolute Homebrew fallback closes all Homebrew-gated routes."""
    brew = "/opt/homebrew/bin/brew"
    prefix = root / "absolute-homebrew"
    keg_bin = prefix / "opt/postgresql@17/bin"
    hba = prefix / "var/postgresql@17/pg_hba.conf"
    hba.parent.mkdir(parents=True)
    hba.write_text(
        "local all all scram-sha-256\nhost all all 127.0.0.1/32 scram-sha-256\nhost all all ::1/128 scram-sha-256\n",
    )
    hba.chmod(0o600)
    calls: list[list[str]] = []

    def runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(command))
        joined = " ".join(command)
        if command == [brew, "--version"]:
            return completed(stdout="Homebrew 4.4.0\n")
        if command == [brew, "list", "--formula"]:
            return completed(stdout="postgresql@17\npgvector\n")
        if command == [brew, "--prefix", "postgresql@17"]:
            return completed(stdout=f"{prefix / 'opt/postgresql@17'}\n")
        if command == [brew, "--prefix"]:
            return completed(stdout=f"{prefix}\n")
        if command == [str(keg_bin / "psql"), "--version"]:
            return completed(stdout="psql (PostgreSQL) 17.2\n")
        if Path(command[0]).name == "nc":
            return completed(stdout="\n")
        if Path(command[0]).name == "lsof":
            return completed(stdout="p321\n")
        if Path(command[0]).name == "launchctl":
            return completed(stdout="pid = 321\n")
        if command[:1] == [str(keg_bin / "pg_isready")]:
            return completed()
        if "rolsuper" in joined:
            return completed(stdout="f|f|f|f|f\n")
        if "pg_get_userbyid(datdba)" in joined or "pg_get_userbyid(nspowner)" in joined:
            return completed(stdout="adaptertest\n")
        if "datacl" in joined:
            return completed(stdout="adaptertest=CTc/adaptertest\n")
        if "pg_available_extensions" in joined or "pg_extension" in joined:
            return completed(stdout="1\n")
        if "pg_roles" in joined or "pg_database" in joined:
            return completed(stdout="1\n")
        return completed()

    def which(name: str) -> str | None:
        if name == "brew":
            return None
        return name if name.startswith(str(keg_bin)) else None

    requests = (
        request_factory(
            root,
            operation_id="request_homebrew_install",
            operation_ref="setup::homebrew.request_install",
        ),
        request_factory(
            root,
            operation_id="install_postgresql",
            operation_ref="bootstrap::postgres.install",
        ),
        request_factory(
            root,
            operation_id="configure_postgresql",
            operation_ref="bootstrap::postgres.configure_solet",
            public_inputs={"solet_name": "adaptertest"},
        ),
    )
    outcomes = [execute(module, request, runner, which) for request in requests]
    check(
        all(outcome["checkpoint_status"] == "verified" for outcome in outcomes),
        "absolute Homebrew fallback verifies every Homebrew-gated operation",
    )
    check(
        all(outcome["error_kind"] != "homebrew_missing" for outcome in outcomes),
        "absolute Homebrew fallback never reports Homebrew missing",
    )
    check(
        [brew, "--version"] in calls,
        "absolute Homebrew fallback executes its version probe",
    )


def check_postgres_keg_resolution(module: ModuleType, root: Path, request_factory: Any, execute: Any, completed: Any, check: Any, now: datetime) -> None:
    """Keg-only PostgreSQL 17 must work without an interactive PATH mutation."""

    from bootstrap_adapter.models import AdapterRuntime, RolePolicyObservation
    from bootstrap_adapter.postgres import apply_postgres_configuration

    request = request_factory(
        root,
        operation_id="install_postgresql",
        operation_ref="bootstrap::postgres.install",
    )
    prefix = root / "postgresql-17-keg"
    keg_bin = prefix / "bin"
    keg_binaries = {str(keg_bin / name) for name in ("psql", "pg_isready", "createuser", "createdb")}
    keg_calls: list[list[str]] = []

    def keg_runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        keg_calls.append(list(command))
        joined = " ".join(command)
        if Path(command[0]).name == "brew" and command[1:] == ["list", "--formula"]:
            return completed(stdout="postgresql@17\npgvector\n")
        if Path(command[0]).name == "brew" and command[1:] == ["--prefix", "postgresql@17"]:
            return completed(stdout=f"{prefix}\n")
        if command == [str(keg_bin / "psql"), "--version"]:
            return completed(stdout="psql (PostgreSQL) 17.10\n")
        if Path(command[0]).name == "nc":
            return completed(stdout="\n")
        if Path(command[0]).name == "lsof":
            return completed(stdout="p321\n")
        if Path(command[0]).name == "launchctl":
            return completed(stdout="pid = 321\n")
        if command[:1] == [str(keg_bin / "pg_isready")]:
            return completed()
        if Path(command[0]).name == "security":
            return completed(44)
        if "pg_available_extensions" in joined:
            return completed(stdout="1\n")
        return completed()

    def keg_which(name: str) -> str | None:
        if name == "brew":
            return "/fixture/brew"
        return name if name in keg_binaries else None

    keg_only = execute(module, request, keg_runner, keg_which)
    check(
        keg_only["checkpoint_status"] == "verified",
        "keg-only PostgreSQL 17 verifies through its brew prefix",
    )
    check(
        ["/fixture/brew", "--prefix", "postgresql@17"] in keg_calls,
        "keg-only PostgreSQL resolves the supported formula prefix",
    )

    runtime = AdapterRuntime(
        run=keg_runner,
        which=keg_which,
        now=lambda: now,
        name="adaptertest",
        target=root,
    )
    policy = RolePolicyObservation(
        role_exists=False,
        database_exists=False,
        role_safe=None,
        database_owner_matches=None,
        schema_exists=False,
        schema_owner_matches=None,
        public_connect_revoked=False,
        vector_installed=False,
        hba_path=None,
        hba_safe=True,
        hba_layout_recognized=True,
        scram_present=True,
    )
    apply_postgres_configuration(
        runtime,
        policy,
        [
            {"id": "postgres.create_role"},
            {"id": "postgres.create_schema"},
            {"id": "postgres.activate_pgvector"},
            {"id": "postgres.revoke_public_connect"},
            {"id": "postgres.reload_configuration"},
        ],
    )
    apply_commands = keg_calls[-6:]
    check(
        {command[0] for command in apply_commands} <= keg_binaries,
        "all PostgreSQL apply commands use resolved absolute keg paths",
    )

    linked_calls: list[list[str]] = []

    def linked_runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).name == "security":
            return completed(44)
        linked_calls.append(list(command))
        joined = " ".join(command)
        if Path(command[0]).name == "brew" and command[1:] == ["list", "--formula"]:
            return completed(stdout="postgresql\npgvector\n")
        if command[1:] == ["--version"] and Path(command[0]).name == "psql":
            return completed(stdout="psql (PostgreSQL) 17.10\n")
        if Path(command[0]).name == "nc":
            return completed(stdout="\n")
        if Path(command[0]).name == "lsof":
            return completed(stdout="p321\n")
        if Path(command[0]).name == "launchctl":
            return completed(stdout="pid = 321\n")
        if Path(command[0]).name == "pg_isready":
            return completed()
        if "pg_available_extensions" in joined:
            return completed(stdout="1\n")
        return completed()

    linked = execute(
        module,
        request,
        linked_runner,
        lambda name: f"/fixture/{name}" if name in {"brew", "psql", "pg_isready"} else None,
    )
    check(
        linked["checkpoint_status"] == "verified",
        "linked PostgreSQL remains usable without a matching versioned keg",
    )
    check(
        ["/fixture/brew", "--prefix", "postgresql"] in linked_calls,
        "linked PostgreSQL considers its installed unversioned formula",
    )
    check(
        ["/fixture/psql", "--version"] in linked_calls,
        "linked PostgreSQL falls back to its working PATH binary",
    )

    absent = execute(
        module,
        request_factory(
            root,
            operation_id="postgres_binary_version_valid",
            operation_ref="bootstrap::postgres.probe_version",
        ),
        lambda command, **_kwargs: completed(stdout=""),
        lambda name: "/fixture/brew" if name == "brew" else None,
    )
    check(absent["checkpoint_status"] == "blocked", "absent PostgreSQL remains unavailable")

    newer_prefix = root / "postgresql-18-keg"
    newer_bin = newer_prefix / "bin"
    newer_binaries = {str(newer_bin / name) for name in ("psql", "pg_isready", "createuser", "createdb")}

    def newer_runner(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).name == "security":
            return completed(44)
        joined = " ".join(command)
        if Path(command[0]).name == "brew" and command[1:] == ["list", "--formula"]:
            return completed(stdout="postgresql@18\npgvector\n")
        if Path(command[0]).name == "brew" and command[1:] == ["--prefix", "postgresql@18"]:
            return completed(stdout=f"{newer_prefix}\n")
        if command == [str(newer_bin / "psql"), "--version"]:
            return completed(stdout="psql (PostgreSQL) 18.1\n")
        if Path(command[0]).name == "nc":
            return completed(stdout="\n")
        if Path(command[0]).name == "lsof":
            return completed(stdout="p321\n")
        if Path(command[0]).name == "launchctl":
            return completed(stdout="pid = 321\n")
        if command[:1] == [str(newer_bin / "pg_isready")]:
            return completed()
        if "pg_available_extensions" in joined:
            return completed(stdout="1\n")
        return completed()

    newer = execute(
        module,
        request,
        newer_runner,
        lambda name: "/fixture/brew" if name == "brew" else name if name in newer_binaries else None,
    )
    check(
        newer["error_kind"] is None,
        "keg-only PostgreSQL 18 is supported",
    )

    both_calls: list[list[str]] = []

    def both_runner(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if Path(command[0]).name == "security":
            return completed(44)
        both_calls.append(list(command))
        if Path(command[0]).name == "brew" and command[1:] == ["list", "--formula"]:
            return completed(stdout="postgresql@17\npostgresql@18\npgvector\n")
        return keg_runner(command, **kwargs)

    both = execute(module, request, both_runner, keg_which)
    check(
        both["checkpoint_status"] == "verified",
        "the supported PostgreSQL 17 keg wins when 17 and 18 are both installed",
    )
    check(
        ["/fixture/brew", "--prefix", "postgresql@17"] in both_calls and ["/fixture/brew", "--prefix", "postgresql@18"] not in both_calls,
        "multiple installed PostgreSQL kegs select the supported major first",
    )
