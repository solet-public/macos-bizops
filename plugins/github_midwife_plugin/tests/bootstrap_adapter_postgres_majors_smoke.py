"""Exercise setup on simulated Homebrew clusters, without touching host services."""

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import bootstrap
from bootstrap_adapter import routes
from bootstrap_adapter.models import AdapterError, AdapterRuntime, PostgresObservation, custom_target
from bootstrap_adapter.postgres import (
    apply_postgres_configuration,
    postgres_configure_actions,
    postgres_install_actions,
    postgres_observation,
)
from bootstrap_adapter.postgres_compatibility import postgres_incompatibility
from bootstrap_adapter.postgres_install import _selected_pg_config
from bootstrap_adapter.protocol import Result, planned_action


def host(
    root: Path,
    installed: tuple[int, ...],
    populated: tuple[int, ...],
    serving: int | None,
    previous: bool = False,
    moved: bool = False,
    login_failed: bool = False,
    path_major: int | None = None,
) -> AdapterRuntime:
    for major in installed:
        tools = root / f"postgresql@{major}" / "bin"
        tools.mkdir(parents=True, exist_ok=True)
        config = tools / "pg_config"
        config.touch(mode=0o755)
    for major in populated:
        folder = root / "var" / f"postgresql@{major}"
        (folder / "base" / "16384").mkdir(parents=True)
        (folder / "PG_VERSION").write_text(str(major))

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        assert not any("CREATE " in arg.upper() for arg in argv), argv
        output = ""
        status = 0
        tool = Path(argv[0]).name
        if argv[1:] == ["list", "--formula"]:
            output = "\n".join(f"postgresql@{major}" for major in installed)
        elif argv[1] == "--prefix":
            output = str(root.joinpath(*argv[2:]))
        elif argv[1:] == ["deps", "--include-build", "pgvector"]:
            output = "postgresql@18\npostgresql@19"
        elif tool == "brew":
            assert argv[1:] == ["--version"], argv
        elif tool == "nc" or tool == "pg_isready":
            status = int(serving is None)
        elif tool == "lsof":
            output = "p321\n"
        elif tool == "ps":
            status = 1
        elif tool == "launchctl":
            status = int(not argv[-1].endswith(f"postgresql@{serving}"))
            output = "pid = 321\n" if not status else ""
        elif tool == "security":
            assert "-w" not in argv
            status = int(not previous or argv[1:] != ["find-generic-password", "-s", "orchid.postgres_state_management_plugin", "-a", "db_password"])
        elif argv[1] == "--version":
            output = "PostgreSQL " + (str(path_major) if tool == "psql" and "@" not in argv[0] and path_major else argv[0].split("@")[-1].split("/")[0])
        elif tool == "psql":
            sql = argv[-1]
            if login_failed:
                status = 1
            elif sql == "SHOW server_version_num":
                output = str(int(str(serving)) * 10000)
            elif sql == "SHOW data_directory":
                output = str(root / "var" / f"postgresql@{serving}")
            elif sql == "SHOW hba_file":
                output = str(root / f"selected-{serving}.conf")
            elif "rolsuper" in sql:
                output = "f|f|f|f|f"
            elif "pg_get_userbyid" in sql:
                output = "orchid"
            elif "datacl" in sql:
                output = ""
            elif "pg_roles" in sql or "pg_extension" in sql:
                output = "1" if moved else ""
            elif "pg_database" in sql:
                output = "1" if moved else ""
            elif "pg_available_extensions" in sql:
                output = "1"
            else:
                output = "t"
        else:
            raise AssertionError(argv)
        return CompletedProcess(argv, status, output, "")

    return AdapterRuntime(
        run,
        lambda name: "/opt/homebrew/bin/brew" if name == "brew" else name,
        lambda: datetime.now(UTC),
        "orchid",
        root,
    )


def check_setup_leaves_alone(request: dict[str, str], runtime: AdapterRuntime) -> None:
    with patch.object(routes, "postgres_observation") as observe:
        for route, operation in ((routes._postgres_configure_route, "configure_postgresql"), (routes._postgres_install_route, "install_postgresql")):
            blocked = route(dict(request, phase="apply", operation_id=operation), runtime)
            assert "leaves it alone" in str(blocked["repair"])
        observe.assert_not_called()


def check_custom_profile_is_looked_at(request: dict[str, str], runtime: AdapterRuntime, value: str) -> None:
    with patch("bootstrap_adapter.postgres.run_public", return_value=CompletedProcess([], 0, "t", "")) as query:
        probe = routes._postgres_probe_route(dict(request, operation_id="postgres_ready"), runtime)
        assert probe["checkpoint_status"] == "verified"
        command = query.call_args.args[1]
        assert value in command or f"rolname='{value}'" in command[-1]
        asked = query.call_count
        policy = routes._postgres_probe_route(dict(request, operation_id="postgres_role_policy_valid"), runtime)
        assert policy["checkpoint_status"] == "verified"
        assert query.call_count == asked


def check_profile_target() -> None:
    with TemporaryDirectory() as temp:
        root = Path(temp)
        runtime = host(root, (18,), (), 18)
        config = root / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        request = {"request_id": "probe", "operation_id": "configure_postgresql", "phase": "probe"}
        for change in ({"database": "renamed"}, {"user": "other"}, {"port": 5544}, {"host": "db"}):
            config.write_text(json.dumps({"user": "orchid"}))
            assert routes._profile_result(request, runtime) is None
            config.write_text(json.dumps({"user": "orchid", **change}))
            check_setup_leaves_alone(request, runtime)
            check_custom_profile_is_looked_at(request, runtime, str(next(iter(change.values()))))
        config.write_text("{invalid")
        with patch.object(routes, "postgres_observation") as observe:
            refusal = routes._postgres_probe_route(dict(request, operation_id="postgres_ready"), runtime)
            assert "Cannot read" in str(refusal["repair"])
            observe.assert_not_called()


def check_profile_probe_needs_no_password_or_path() -> None:
    """A server that trusts the administrator only, on a Mac whose PATH has no psql."""
    with TemporaryDirectory() as temp:
        root = Path(temp)
        base = host(root, (18,), (), 18)
        config = root / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        keg = str(root / "postgresql@18" / "bin" / "psql")
        roles = {"orchid_login"}

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            if Path(argv[0]).name != "psql":
                return base.run(argv, **kwargs)
            assert argv[0] == keg, argv
            login = argv[argv.index("-U") + 1]
            if login in ("orchid", "orchid_login"):
                return CompletedProcess(argv, 2, "", "fe_sendauth: no password supplied")
            found = any(f"rolname='{role}'" in argv[-1] for role in roles) or "rolname=current_user" in argv[-1]
            return CompletedProcess(argv, 0, "t" if found else "f", "")

        runtime = replace(base, run=run, which=lambda name: None if name == "psql" else name)
        request = {"request_id": "probe", "operation_id": "postgres_ready", "phase": "probe"}
        for settings in ({"database": "renamed", "user": "orchid"}, {"user": "orchid_login"}):
            roles = {settings["user"]}
            config.write_text(json.dumps(settings))
            assert routes._postgres_probe_route(request, runtime)["checkpoint_status"] == "verified", settings
        roles = set()
        missing = routes._postgres_probe_route(request, runtime)
        assert missing["checkpoint_status"] == "blocked"
        assert "brew services" not in str(missing["repair"])


def check_profile_change_after_probe() -> None:
    with TemporaryDirectory() as temp:
        root = Path(temp)
        base = host(root, (18,), (), 18)
        config = root / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            calls.append(argv)
            return base.run(argv, **kwargs)

        runtime = replace(base, run=run)
        request = {"request_id": "apply", "operation_id": "install_postgresql", "phase": "apply"}
        observed = PostgresObservation(True, "brew", True, True, 18, True, True)
        for change in ({"database": "renamed"}, {"user": "other"}, {"port": 5544}):
            config.write_text(json.dumps({"user": "orchid"}))
            assert custom_target(runtime) is None
            config.write_text(json.dumps({"user": "orchid", **change}))
            calls.clear()
            try:
                apply_postgres_configuration(runtime, Mock(), [{"id": "postgres.create_role"}], observed)
            except AdapterError as exc:
                assert "leaves it alone" in str(exc)
            else:
                raise AssertionError("a changed profile reached PostgreSQL")
            assert not calls, calls
            with (
                patch.object(routes, "postgres_observation", return_value=observed),
                patch.object(routes, "postgres_evidence", return_value=[]),
                patch.object(routes, "apply_postgres_install_actions") as apply,
            ):
                refused = routes._ordinary_install_route(request, runtime)
                assert "leaves it alone" in str(refused["repair"])
                apply.assert_not_called()


def main() -> None:
    check_profile_target()
    check_profile_probe_needs_no_password_or_path()
    check_profile_change_after_probe()
    for major in (17, 18, 19, 20):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = host(root, (major,), (), major)
            observed = postgres_observation(runtime)
            formula = f"postgresql@{major}"
            assert observed.formula == formula
            assert _selected_pg_config(runtime, "brew", formula) == root / formula / "bin/pg_config"
            stopped = postgres_observation(host(root, (major,), (), None))
            assert any(action["target"].endswith(formula) for action in postgres_install_actions(stopped))
            assert observed.major == major and not postgres_incompatibility(observed), observed
            assert observed.hba_path == root / f"selected-{major}.conf"
    with TemporaryDirectory() as temp:
        failed = host(Path(temp), (17,), (17,), 17, login_failed=True)
        assert postgres_incompatibility(postgres_observation(failed)) == "postgres_admin_connection_failed"
        assert "Carry the data" not in _probe(failed, "postgres_ready")["repair"]
    _check_selection()
    with TemporaryDirectory() as temp:
        _check_exchanged_server(Path(temp))
    _check_probes()
    _check_fresh_install()


def _check_exchanged_server(root: Path) -> None:
    runtime = host(root, (19,), (), 19, previous=True, moved=False)
    run = Mock(wraps=runtime.run)
    result = routes._postgres_configure_route(
        {"request_id": "apply", "operation_id": "configure_postgresql", "phase": "apply", "approval_fingerprint": "a" * 64, "dry_run": False},
        replace(runtime, run=run),
    )
    calls = [call.args[0] for call in run.call_args_list]
    assert any(Path(args[0]).name == "psql" and "FROM pg_database" in args[-1] and "orchid" in args[-1] for args in calls)
    assert result["checkpoint_status"] == "blocked" and "has no database orchid" in result["repair"], result
    for args in calls:
        assert Path(args[0]).name not in ("createuser", "createdb"), args
        if Path(args[0]).name == "psql":
            assert args[-1].startswith(("SHOW ", "SELECT ")), args
        if Path(args[0]).name == "security":
            assert args[1] == "find-generic-password", args


def _check_selection() -> None:
    for versions, data, serving, previous, moved, expected in (
        ((17, 19), (), None, False, False, 17),
        ((17, 19), (19,), None, False, False, 19),
        ((17, 19), (17, 19), None, False, False, None),
        ((17, 19), (17,), 19, True, False, None),
        ((17, 19), (17, 19), 19, True, True, 19),
        ((18,), (17,), 18, True, True, 18),
        ((17, 18), (17,), 17, True, True, 17),
        ((17,), (19,), 17, True, False, None),
        ((17,), (19,), None, False, False, None),
        ((), (14,), None, False, False, 19),
        ((17,), (14,), None, False, False, 17),
        ((17,), (14,), None, True, False, None),
        ((16,), (), 16, False, False, None),
        ((), (), None, False, False, 19),
    ):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = host(root, versions, data, serving, previous, moved)
            observed = postgres_observation(runtime)
            if expected is None:
                _check_refusal(runtime, root, versions, data, serving)
                assert postgres_incompatibility(observed), observed
                if observed.repair:
                    assert not postgres_install_actions(observed)
                    assert not postgres_configure_actions(observed, None, "orchid")
            else:
                assert not postgres_incompatibility(observed), observed
                assert observed.formula == f"postgresql@{expected}", observed
                _check_targets(observed)


def _check_refusal(runtime: AdapterRuntime, root: Path, versions: tuple[int, ...], data: tuple[int, ...], serving: int | None) -> None:
    repair = _probe(runtime, "postgres_ready")["repair"]
    for version in data:
        assert str(root / "var" / f"postgresql@{version}") in repair, repair
    if versions == (17,):
        assert ("brew install postgresql@19" if data == (19,) else "17 or newer") in repair, repair
    if serving == 16:
        assert "17 or newer" in repair, repair
    if serving == 19:
        result = routes._postgres_configure_route(
            {
                "request_id": "apply",
                "operation_id": "configure_postgresql",
                "phase": "apply",
                "approval_fingerprint": "a" * 64,
                "dry_run": False,
            },
            runtime,
        )
        assert result["checkpoint_status"] == "blocked" and result["repair"] == repair, result


def _probe(runtime: AdapterRuntime, operation: str) -> Result:
    return routes._postgres_probe_route({"request_id": "probe", "operation_id": operation, "phase": "probe"}, runtime)


def _check_probes() -> None:
    for versions, serving in (((17, 18), 17), ((17, 18), 18), ((18,), 18)):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = host(root, versions, (17,), serving, True, True)
            hba = root / f"selected-{serving}.conf"
            hba.write_text("local all all trust\nhost all all 127.0.0.1/32 trust\nhost all all ::1/128 trust\n")
            assert postgres_observation(runtime).hba_path == hba
            policy = _probe(runtime, "postgres_role_policy_valid")
            if serving == 18:
                assert all(item in policy["repair"] for item in (str(hba), "scram-sha-256", "pg_reload_conf()")), policy
            else:
                assert policy["error_kind"] == "postgres_scram_missing", policy
    with TemporaryDirectory() as temp:
        runtime = host(Path(temp), (17, 18), (17,), 18, True)
        for operation in ("postgres_ready", "postgres_role_policy_valid"):
            result = _probe(runtime, operation)
            assert result["checkpoint_status"] == "blocked"
            assert "brew services start postgresql@17" in result["repair"], result
            assert all(f"postgresql@{major}" in result["repair"] for major in (17, 18)), result


def _check_fresh_install() -> None:
    with TemporaryDirectory() as temp:
        runtime = host(Path(temp), (), (), None)
        assert postgres_install_actions(postgres_observation(runtime)) == [
            planned_action(
                "postgres.install_homebrew_formula",
                "Install PostgreSQL 19 with Homebrew",
                "package_install",
                "homebrew:postgresql@19",
                "postgres_binary_absent",
            ),
            planned_action(
                "postgres.start_homebrew_service",
                "Start the PostgreSQL 19 Homebrew service",
                "service_start",
                "homebrew:postgresql@19",
                "postgres_service_not_running",
            ),
            planned_action(
                "postgres.install_pgvector_formula",
                "Install pgvector with Homebrew for postgresql@19",
                "package_install",
                "homebrew:pgvector",
                "pgvector_not_available",
            ),
        ]
        external = host(Path(temp), (), (), None, path_major=18)
        client = postgres_observation(external)
        assert client.major == 18 and not client.homebrew_managed
        assert postgres_install_actions(client) == postgres_install_actions(postgres_observation(runtime))
        with patch.object(bootstrap, "_resolution_runtime", return_value=external):
            result = bootstrap.ensure_postgres(Mock())
            assert result["status"] == "needs_user_action"
            assert "brew install postgresql@19 && brew services start postgresql@19" in result["detail"]
        commands = (("install", "postgresql@19"), ("services", "start", "postgresql@19"))
        with (
            patch.object(bootstrap, "_resolution_runtime", return_value=runtime),
            patch.object(bootstrap, "_run_confirmed_brew_step") as run_step,
        ):
            bootstrap.ensure_postgres(Mock())
            assert run_step.call_args.kwargs["command_arguments"] == commands


def _check_targets(observed: PostgresObservation) -> None:
    for action in postgres_install_actions(observed):
        # A fresh server's pgvector is Homebrew's own package.
        assert action["target"].endswith(observed.formula) or action["target"] == "homebrew:pgvector", action


if __name__ == "__main__":
    main()
