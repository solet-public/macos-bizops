"""Exercise independent and Homebrew servers without touching host services."""

from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from bootstrap_adapter_postgres_majors_smoke import (
    host,
    postgres_install_actions,
    postgres_observation,
)
from github_midwife_plugin.credential_seed import _postgres_env
from solet_manager.postgres_tools import client_env as _census_env

from bootstrap_adapter.models import (
    AdapterError,
    AdapterRuntime,
    PostgresObservation,
    RolePolicyObservation,
)
from bootstrap_adapter.postgres import (
    apply_postgres_configuration,
    client_env,
    postgres_configure_actions,
    role_policy_observation,
    unsafe_policy_error,
)


def check_app(root: Path, on_path: bool) -> None:
    runtime = host(root, (), (), 19)
    tools = root / "Postgres.app/Contents/Versions/19/bin"
    data = root / "Library/Application Support/Postgres/var-19"
    data.mkdir(parents=True, exist_ok=True)
    access = data / "custom.conf"
    access.write_text("local all all trust\n")
    access.chmod(0o600)
    queries: list[str] = []

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        tool = Path(argv[0]).name
        assert tool != "brew", argv
        if tool == "ps":
            return CompletedProcess(argv, 0, str(tools / "postgres") + "\n", "")
        if tool == "psql":
            if "FROM pg_roles" in argv[-1] or "FROM pg_database" in argv[-1]:
                return CompletedProcess(argv, 0, "", "")
            queries.append(argv[-1])
            paths = {"SHOW data_directory": data, "SHOW hba_file": access}
            if argv[-1] in paths:
                return CompletedProcess(argv, 0, str(paths[argv[-1]]), "")
        if "SELECT 1" in argv:
            env = kwargs["env"]
            assert isinstance(env, dict) and env["PGHOST"] == "localhost"
            return CompletedProcess(argv, 1, "", "password authentication failed") if on_path or access.read_text().startswith("local all orchid ") else CompletedProcess(argv, 0, "1", "")
        if tool in ("createuser", "createdb") or "-c" in argv:
            return CompletedProcess(argv, 0, "1", "")
        return runtime.run(argv, **kwargs)

    def which(name: str) -> str | None:
        if name == "brew":
            return None
        if Path(name).name in ("psql", "pg_isready", "pg_config", "createdb"):
            return name if on_path or Path(name).parent == tools else None
        return name

    with patch("bootstrap_adapter.postgres_compatibility.resolve_brew_executable", return_value=None):
        app = replace(runtime, run=run, which=which)
        observed = postgres_observation(app)
        policy = role_policy_observation(app, observed)
        actions = postgres_configure_actions(observed, policy, app.name)
        assert {a["id"] for a in actions} >= {
            "postgres.create_role",
            "postgres.create_database",
            "postgres.create_schema",
            "postgres.activate_pgvector",
            "postgres.revoke_public_connect",
            "postgres.edit_pg_hba_scram",
        }
        exercise_access(app, observed, access, root, on_path)
    assert observed.ready and observed.major == 19, observed
    assert observed.pgvector_available and not observed.homebrew_managed
    assert "5432" in observed.formula and "SHOW hba_file" in queries and observed.hba_path == access
    assert not postgres_install_actions(observed)


def exercise_access(app: AdapterRuntime, observed: PostgresObservation, access: Path, root: Path, on_path: bool) -> None:
    policy = role_policy_observation(app, observed)
    actions = postgres_configure_actions(observed, policy, app.name)
    run = app.run
    hidden = replace(observed, hba_path=root / "private.conf")
    remote = role_policy_observation(app, hidden)
    plan = postgres_configure_actions(hidden, remote, app.name)
    assert not any(a["id"] == "postgres.edit_pg_hba_scram" for a in plan)
    assert unsafe_policy_error(remote) is None

    def partial(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        if "FROM pg_database" in argv[-1]:
            return CompletedProcess(argv, 0, "1", "")
        return run(argv, **kwargs)

    conflict = role_policy_observation(replace(app, run=partial), observed)
    assert unsafe_policy_error(conflict) == "postgres_role_database_inconsistent"
    check_password(app, remote, plan, hidden, on_path)
    assert "localhost:5432" in str(actions) and "all all" not in str(actions)
    apply_postgres_configuration(app, policy, actions, observed)
    assert access.read_text().endswith("local all all trust\n")
    assert access.read_text().count("scram-sha-256") == 3


def check_password(
    app: AdapterRuntime,
    remote: RolePolicyObservation,
    plan: list[dict[str, Any]],
    hidden: PostgresObservation,
    on_path: bool,
) -> None:
    try:
        apply_postgres_configuration(app, remote, plan, hidden)
    except AdapterError as exc:
        assert not on_path
        assert "private.conf" in str(exc) and "127.0.0.1/32" in str(exc), exc
    else:
        assert on_path, "trust accepted a wrong password"


def check_stops(root: Path) -> None:
    for major, expected in (
        (16, "17 or newer"),
        (17, "pgvector"),
        (18, "bootstrap_adapter.postgres_choice"),
        (None, "bootstrap_adapter.postgres_choice"),
    ):
        runtime = host(root, (), (), 19)
        tools = root / "EDB" / "bin"
        tools.mkdir(parents=True, exist_ok=True)
        (tools.parent / "share/postgresql/extension").mkdir(parents=True, exist_ok=True)

        def refuse(
            argv: list[str],
            tools: Path = tools,
            major: int | None = major,
            runtime: AdapterRuntime = runtime,
            **kwargs: object,
        ) -> CompletedProcess[str]:
            tool = Path(argv[0]).name
            if tool == "ps":
                return CompletedProcess(argv, 0, str(tools / "postgres"), "")
            if tool == "postgres" and major:
                return CompletedProcess(argv, 0, f"PostgreSQL {major}.1", "")
            if tool in ("psql", "postgres", "pg_config"):
                return CompletedProcess(argv, 1, "", "denied")
            return runtime.run(argv, **kwargs)

        observed = postgres_observation(replace(runtime, run=refuse))
        assert not postgres_install_actions(observed) and expected in (observed.repair or ""), observed
        assert major not in (16, 17) or "password" not in str(observed.repair)

    attempts: list[object] = []
    app = host(root, (), (), 19)

    def unanswered(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        if Path(argv[0]).name == "ps":
            return CompletedProcess(argv, 0, "/Applications/Postgres.app/Contents/Versions/19/bin/postgres", "")
        if Path(argv[0]).name == "psql":
            attempts.append(kwargs["timeout"])
            return CompletedProcess(argv, 2, "", 'Postgres.app failed to verify "trust" authentication')
        return app.run(argv, **kwargs)

    waiting = postgres_observation(replace(app, run=unanswered))
    assert attempts == [65] and "click OK" in str(waiting.repair) and "password" not in str(waiting.repair)
    assert not postgres_install_actions(waiting)
    previous = postgres_observation(host(root, (), (), None, previous=True))
    assert previous.repair and "Start" in previous.repair and not postgres_install_actions(previous)


def check_load(app: AdapterRuntime, binaries: dict[str, str | None], observed: PostgresObservation, calls: list[str]) -> None:
    from bootstrap_adapter.postgres import prepare_vector_paths

    statements = prepare_vector_paths(app, binaries, observed, "admin")
    assert calls[0].startswith("LOAD ")
    assert len(statements) == 2
    prefix = ["ALTER", "DATABASE", f'"{app.name}"', "SET"]
    assert [statement.split(maxsplit=4)[:4] for statement in statements] == [prefix, prefix]
    assert "$system:" in statements[0]
    assert "$libdir:" in statements[1]
    assert not postgres_install_actions(observed)

    def refuse_load(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        assert argv[-1].startswith("LOAD ")
        return CompletedProcess(argv, 1, "", "incompatible library")

    try:
        prepare_vector_paths(replace(app, run=refuse_load), binaries, observed, "admin")
    except AdapterError as exc:
        assert "incompatible library" in str(exc) and "Install pgvector" in str(exc)
    else:
        raise AssertionError("setup continued after LOAD failed")


def check_vector(root: Path) -> None:
    from bootstrap_adapter.postgres import independent_vector
    from bootstrap_adapter.postgres_install import _install_vector

    runtime = host(root, (), (), 18)
    brew = str(root / "bin/brew")
    binaries: dict[str, str | None] = {"psql": "psql"}
    package = root / "opt/pgvector"
    library = package / "lib/postgresql@18/vector.dylib"
    control = package / "share/postgresql@18/extension/vector.control"
    calls: list[str] = []

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        calls.append(argv[-1])
        if argv[0] == brew:
            assert argv[1:] == ["deps", "--include-build", "pgvector"]
            return CompletedProcess(argv, 0, "postgresql@18", "")
        return CompletedProcess(argv, 0, "$system" if "extension_control_path" in argv[-1] else "$libdir", "")

    app = replace(runtime, run=run)
    assert independent_vector(app, binaries, brew, 18) == (False, None)
    library.parent.mkdir(parents=True)
    assert "brew upgrade pgvector" in str(independent_vector(app, binaries, brew, 18)[1])
    control.parent.mkdir(parents=True)
    control.touch()
    library.touch()
    calls.clear()
    assert independent_vector(app, binaries, brew, 18) == (True, None)
    assert not calls
    observed = PostgresObservation(True, brew, True, False, 18, True, True)
    check_load(app, binaries, observed, calls)
    with (
        patch("bootstrap_adapter.postgres_install.run_homebrew_install_required"),
        patch("bootstrap_adapter.postgres_install.postgres_observation", return_value=observed),
        patch("bootstrap_adapter.postgres_install.install_pgvector_from_source") as source,
    ):
        _install_vector(app, brew, {"target": "homebrew:pgvector"}, [])
        source.assert_not_called()


def external_host(root: Path, populated: tuple[int, ...], present: bool) -> AdapterRuntime:
    """A marked solet beside a listener that no Homebrew job owns."""
    app = host(root, (), populated, 19, previous=True, moved=present)

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        if Path(argv[0]).name == "ps":
            return CompletedProcess(argv, 0, "/Applications/Postgres.app/Contents/Versions/19/bin/postgres", "")
        return app.run(argv, **kwargs)

    return replace(app, run=run)


def check_prior_install() -> None:
    """A marked solet is never given a new database, whoever made the server."""
    for populated in ((), (17,)):
        for present in (False, True):
            with TemporaryDirectory() as temp:
                observed = postgres_observation(external_host(Path(temp), populated, present))
                if present:
                    assert observed.ready and not observed.repair, observed
                    continue
                assert "no database orchid" in str(observed.repair), observed
                assert not postgres_install_actions(observed)
                assert not postgres_configure_actions(observed, None, "orchid")


def check_prior_install_on_homebrew() -> None:
    for previous, present, stops in ((True, False, True), (True, True, False), (False, False, False)):
        with TemporaryDirectory() as temp:
            observed = postgres_observation(host(Path(temp), (18,), (), 18, previous=previous, moved=present))
            assert ("no database orchid" in str(observed.repair)) is stops, observed
            assert bool(observed.repair) is stops, observed
    with TemporaryDirectory() as temp:
        stopped = postgres_observation(host(Path(temp), (18,), (), None, previous=True))
        assert "Start" in str(stopped.repair) and not postgres_install_actions(stopped), stopped


def check_client_inputs(root: Path) -> None:
    """An inherited address or service entry must not move a client off localhost."""
    app = host(root, (18,), (), 18)
    seen: list[dict[str, str]] = []

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        if Path(argv[0]).name in ("psql", "pg_isready") and "--version" not in argv:
            env = kwargs.get("env")
            assert isinstance(env, dict), argv
            seen.append(env)
        return app.run(argv, **kwargs)

    with patch.dict("os.environ", {"PGHOSTADDR": "192.0.2.1", "PGSERVICE": "elsewhere"}):
        postgres_observation(replace(app, run=run))
        seen.extend((client_env(), _postgres_env()))
        census = _census_env()
    assert len(seen) > 4
    for env in seen:
        assert "PGHOSTADDR" not in env and "PGSERVICE" not in env, env
        assert env["PGHOST"] == "localhost" and env["PGPORT"] == "5432"
    # The census names its host and port as arguments, so nothing inherited may say otherwise.
    assert not {"PGHOSTADDR", "PGSERVICE", "PGHOST", "PGPORT"} & census.keys(), census


def main() -> None:
    check_prior_install()
    check_prior_install_on_homebrew()
    with TemporaryDirectory() as temp:
        check_client_inputs(Path(temp))
    with TemporaryDirectory() as temp:
        root = Path(temp)
        for major in (None, 17, 18, 19):
            installed = (major,) if major else ()
            observed = postgres_observation(host(root, installed, (), major))
            assert observed.ready == bool(major) and observed.major == major, observed
            assert bool(postgres_install_actions(observed)) == (major is None)
        foreign = replace(
            observed,
            ready=True,
            major=18,
            homebrew_managed=False,
            pgvector_available=False,
            brew_path="/opt/homebrew/bin/brew",
            repair=None,
        )
        assert [a["target"] for a in postgres_install_actions(foreign)] == ["homebrew:pgvector"]
        check_vector(root)
        check_stops(root)
        check_app(root, True)
        check_app(root, False)


if __name__ == "__main__":
    main()
