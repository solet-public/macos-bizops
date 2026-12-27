"""No live PostgreSQL or Keychain calls. Exercise EDB's hidden listener and terminal login."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

from bootstrap_adapter_postgres_majors_smoke import host
from solet_manager.operation_records import operation_request

import bootstrap
from bootstrap_adapter import postgres_choice as choice
from bootstrap_adapter import routes
from bootstrap_adapter.models import AdapterRuntime, PostgresTarget
from bootstrap_adapter.postgres import client_env, postgres_install_actions, postgres_observation, profile_probe
from bootstrap_adapter.postgres_compatibility import login_repair, port_in_use_repair, postgres_incompatibility


def main() -> None:
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        root = Path(folder)
        runtime = host(root, (), (), 18)
        tools = "/Library/PostgreSQL/18/bin/"
        calls: list[list[str]] = []

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            calls.append(argv)
            tool = Path(argv[0]).name
            if tool in ("lsof", "ps", "psql", "security"):
                return CompletedProcess(argv, 1, "", "login refused")
            if tool in ("nc", "pg_isready"):
                return CompletedProcess(argv, 0, "", "")
            return runtime.run(argv, **kwargs)

        def which(name: str) -> str | None:
            return name if name.startswith(tools) else None

        observed = postgres_observation(replace(runtime, run=run, which=which))
        assert postgres_incompatibility(observed) == "postgres_choice_required", observed
        assert any(cmd[0] == tools + "psql" for cmd in calls)
        assert "bootstrap_adapter.postgres_choice orchid" in str(observed.repair)
        assert not choice.record_path("orchid").exists()
        with patch("sys.stdin.isatty", return_value=False), patch("getpass.getpass") as prompt:
            assert choice.ask("orchid") == 2
            prompt.assert_not_called()
        for major in (16, 17):

            def hidden(argv: list[str], major: int = major, **kwargs: object) -> CompletedProcess[str]:
                if argv[:2] == ["/bin/ps", "-axo"]:
                    return CompletedProcess(argv, 0, f"/Library/PostgreSQL/{major}/bin/postgres", "")
                if argv[0].endswith("/postgres") and "--version" in argv:
                    return CompletedProcess(argv, 0, f"postgres (PostgreSQL) {major}.1", "")
                if argv[0].endswith("/pg_config"):
                    return CompletedProcess(argv, 0, str(root), "")
                return run(argv, **kwargs)

            (root / "extension").mkdir(exist_ok=True)
            refused = postgres_observation(replace(runtime, run=hidden, which=which))
            assert "bootstrap_adapter.postgres_choice" not in str(refused.repair), refused
        _login_test(tools)
    _app_waits_for_a_click()
    _app_asks_for_a_password()
    _app_window_leaves_readiness_unanswered()
    _login_that_answers_needs_no_readiness()
    _login_wait_fits_the_preview_budget()
    _server_not_running()
    _bootstrap_asks()
    _old_server_names_the_other_way()
    _saved_login_stays_with_its_server()


APP = "/Applications/Postgres.app/Contents/Versions/19/bin/"
UNCONFIRMED = 'FATAL:  Postgres.app failed to verify "trust" authentication'
NO_PASSWORD = "fe_sendauth: no password supplied"


def _app_tool(name: str) -> str | None:
    return name if name.startswith(APP) else None


def _app_host(root: Path, logins: list[list[str]], answer: str) -> AdapterRuntime:
    """A running Postgres.app whose every login gets one answer; an empty answer is no answer."""
    runtime = host(root, (), (), 19)

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        if Path(argv[0]).name == "ps":
            return CompletedProcess(argv, 0, APP + "postgres", "")
        if Path(argv[0]).name == "psql":
            logins.append(argv)
            assert kwargs["timeout"] == 65
            if not answer:
                raise TimeoutExpired(argv, 65)
            return CompletedProcess(argv, 2, "", answer)
        return runtime.run(argv, **kwargs)

    return replace(runtime, run=run)


def _probe_route(app: AdapterRuntime) -> dict[str, object]:
    request = {"request_id": "r", "operation_id": "postgres_ready", "phase": "probe", "probe_purpose": "completion"}
    with patch.object(routes, "result", side_effect=lambda _request, **fields: fields):
        return routes._postgres_probe_route(request, app)


def _terminal(psql: list[tuple[int, str]], typed: list[str], listening: list[bool] | None = None) -> tuple[int, str, int]:
    """Run the question with typed answers; returns exit code, screen text and passwords asked."""
    answers = iter(psql)
    ports = iter(listening or [])

    def fake(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        if argv[0] == "/usr/bin/nc":
            return CompletedProcess(argv, 0 if next(ports, True) else 1, "", "")
        if argv[0] == APP + "psql":
            status, text = next(answers)
            return CompletedProcess(argv, status, "t" if not status else "", text)
        if argv[0] == "/bin/ps":
            return CompletedProcess(argv, 0, APP + "postgres", "")
        if argv[0] == "/usr/sbin/lsof":
            return CompletedProcess(argv, 0, "p321\n", "")
        return CompletedProcess(argv, 0 if argv[0] == "/usr/bin/security" else 1, "", "")

    output = StringIO()
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("shutil.which", side_effect=_app_tool),
        patch("builtins.input", side_effect=typed),
        patch("getpass.getpass", return_value="secret-77") as password,
        patch("subprocess.run", side_effect=fake),
        redirect_stdout(output),
        patch.object(output, "isatty", return_value=True),
    ):
        status = choice.ask("orchid")
    assert next(answers, None) is None, "a login that was expected did not happen"
    return status, output.getvalue(), password.call_count


def _app_waits_for_a_click() -> None:
    """State 4: its own question, no user name or password, and the sentence for an agent."""
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        for answer in (UNCONFIRMED, ""):
            logins: list[list[str]] = []
            app = _app_host(Path(folder), logins, answer)
            observed = postgres_observation(app)
            assert observed.repair == choice.app_agent_text(app.target, "orchid"), observed
            assert len(logins) == 1, "each login raises a window"
            assert postgres_incompatibility(observed) == "postgres_choice_required"
            blocked = _probe_route(app)
            assert (blocked["error_kind"], blocked["repair"]) == ("postgres_choice_required", choice.app_agent_text(app.target, "orchid"))
        _clicks_in_the_question()


def _clicks_in_the_question() -> None:
    status, screen, asked = _terminal([(2, UNCONFIRMED), (2, UNCONFIRMED), (0, "")], ["1", "1"])
    assert (status, asked) == (0, 0), screen
    assert f"{choice.POSTGRES_APP_WAITS} Nobody clicked OK." in screen
    assert "1  Use it. The window comes again; click OK in it." in screen
    assert screen.index("Click OK in it.") < screen.index("Nobody clicked OK.")
    assert "User name" not in screen and not choice.record_path("orchid").exists()
    assert _terminal([(2, UNCONFIRMED)], [""])[0] == 3


def _app_asks_for_a_password() -> None:
    """State 3 on a Postgres.app: the usual question."""
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        app = _app_host(Path(folder), [], NO_PASSWORD)
        observed = postgres_observation(app)
        assert observed.repair == choice.agent_text(app.target, "orchid"), observed
        assert _probe_route(app)["error_kind"] == "postgres_choice_required"
        status, screen, asked = _terminal([(2, NO_PASSWORD), (0, "")], ["1", ""])
        assert (status, asked) == (0, 1), screen
        assert "setup could not log in to it." in screen and "You give a user name and password" in screen
        assert "secret-77" not in screen + choice.record_path("orchid").read_text()


def _unanswered_host(root: Path, calls: list[list[str]], answer: str, program: str | None) -> AdapterRuntime:
    """pg_isready gets no answer; ``program`` holds the port, and ``None`` is an owner nobody can name."""
    app = _app_host(root, [], answer)

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
        calls.append(argv)
        tool = Path(argv[0]).name
        if tool == "pg_isready":
            return CompletedProcess(argv, 2, "", "")
        if tool == "lsof" and program is None:
            return CompletedProcess(argv, 1, "", "")
        if tool == "ps" and program:
            return CompletedProcess(argv, 0, program, "")
        return app.run(argv, **kwargs)

    # An installed server of another maker, so the port is not read as an unrelated program's.
    return replace(app, run=run, which=lambda name: APP + name if name == "postgres" else app.which(name))


def _app_window_leaves_readiness_unanswered() -> None:
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        root = Path(folder)
        for answer in (UNCONFIRMED, ""):
            calls: list[list[str]] = []
            app = _unanswered_host(root, calls, answer, APP + "postgres")
            window = choice.app_agent_text(app.target, "orchid")
            observed = postgres_observation(app)
            assert observed.repair == window, observed
            assert postgres_incompatibility(observed) == "postgres_choice_required"
            assert not postgres_install_actions(observed)
            _one_login_and_no_change(calls)
            calls.clear()
            blocked = _probe_route(app)
            assert (blocked["error_kind"], blocked["repair"]) == ("postgres_choice_required", window), blocked
            _one_login_and_no_change(calls)
        _unanswered_port_makes_no_app_claim(root)
        assert not choice.record_path("orchid").exists()


def _unanswered_port_makes_no_app_claim(root: Path) -> None:
    """A refused login, an unrelated program and an unknown owner keep the port sentence."""
    refused = postgres_observation(_unanswered_host(root, [], NO_PASSWORD, APP + "postgres"))
    assert refused.repair == port_in_use_repair(5432), refused
    for program in ("/usr/local/bin/nginx", None):
        calls: list[list[str]] = []
        other = postgres_observation(_unanswered_host(root, calls, "", program))
        assert "Postgres.app" not in str(other.repair), other
        assert not [cmd for cmd in calls if Path(cmd[0]).name == "psql"], calls


def _login_that_answers_needs_no_readiness() -> None:
    """A click during the wait: the version the login returns counts as much as pg_isready."""
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        answered = _unanswered_host(Path(folder), [], "", APP + "postgres")

        def clicked(readiness: int) -> AdapterRuntime:
            def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
                tool = Path(argv[0]).name
                if tool == "pg_isready":
                    return CompletedProcess(argv, readiness, "", "")
                if tool == "psql":
                    return CompletedProcess(argv, 0, "190001" if argv[-1] == "SHOW server_version_num" else "1", "")
                return answered.run(argv, **kwargs)

            return replace(answered, run=run)

        ready = postgres_observation(clicked(0))
        observed = postgres_observation(clicked(2))
        assert observed == ready, (observed, ready)
        assert (observed.ready, observed.port_taken, observed.repair) == (True, False, None), observed
        assert postgres_incompatibility(observed) is None, observed


def _login_wait_fits_the_preview_budget() -> None:
    """A fake clock runs the whole login wait inside the budget of the Manager's preview request."""
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        app = _unanswered_host(Path(folder), [], "", APP + "postgres")
        transaction = SimpleNamespace(name="orchid", target=str(app.target), answers_fingerprint="sha256:" + "a" * 64)
        bundle = SimpleNamespace(flow_id="macos.repository_setup", source_revision="a" * 40)
        operation = SimpleNamespace(operation_id="install_postgresql", operation_ref="bootstrap::postgres.install", public_inputs={})
        budget = operation_request(cast(Any, transaction), cast(Any, bundle), cast(Any, operation), phase="probe", probe_purpose="preview", approval=None, attempt=1).timeout_seconds
        elapsed: list[float] = [0]

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            if Path(argv[0]).name == "psql":
                elapsed[0] += cast(float, kwargs["timeout"])
                assert elapsed[0] <= budget, f"adapter_timeout: {elapsed[0]} s of a {budget} s budget"
            return app.run(argv, **kwargs)

        blocked = _probe_route(replace(app, run=run))
        assert elapsed[0] > 30, elapsed
        assert (blocked["error_kind"], blocked["repair"]) == ("postgres_choice_required", choice.app_agent_text(app.target, "orchid")), blocked
        assert "click OK in the window that comes, and in each further one" in str(blocked["repair"])


def _one_login_and_no_change(calls: list[list[str]]) -> None:
    logins = [cmd for cmd in calls if Path(cmd[0]).name == "psql"]
    assert len(logins) == 1 and logins[0][-1] == "SHOW server_version_num", logins
    changing = {"start", "restart", "install", "add-generic-password", "-i", "createdb", "createuser", "initdb", "pg_ctl"}
    assert not [cmd for cmd in calls if changing & {Path(cmd[0]).name, *cmd[1:]}], calls


def _server_not_running() -> None:
    """State 8: installed by another maker and not running; answer 1 after starting it."""
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        runtime = host(Path(folder), (), (), None)

        def which(name: str) -> str | None:
            if name == "postgres":
                return APP + "postgres"
            return runtime.which(name)

        app = replace(runtime, which=which)
        observed = postgres_observation(app)
        assert str(observed.repair).startswith("PostgreSQL is installed on this Mac but not running."), observed
        assert "they start it and run this in their own Terminal" in str(observed.repair)
        assert postgres_incompatibility(observed) == "postgres_choice_required"
        assert not postgres_install_actions(observed)
        assert _probe_route(app)["error_kind"] == "postgres_choice_required"
        _starts_it_then_answers()


def _starts_it_then_answers() -> None:
    status, screen, asked = _terminal([(0, "")], ["1", "1"], [False, False, True])
    assert (status, asked) == (0, 0), screen
    assert screen.startswith("PostgreSQL is installed on this Mac but not running.\n  1  Use it. Start it first, then press 1.")
    assert "still not running" in screen
    status, screen, asked = _terminal([(2, NO_PASSWORD), (0, "")], ["1", "1", ""], [False, True])
    assert (status, asked) == (0, 1), screen
    assert _terminal([], [""], [False])[0] == 3


def _bootstrap_asks() -> None:
    """bootstrap.py runs the question for the sentence that names no command."""
    context = Mock(confirm=bootstrap.confirm_interactive)
    states = [
        (bootstrap.PostgresState.RUNNING_WRONG_VERSION, choice.app_agent_text(Path("/t"), "orchid")),
        (bootstrap.PostgresState.RUNNING_HEALTHY_COMPATIBLE, "ready"),
    ]
    with (
        patch.object(bootstrap, "probe_postgres", side_effect=states),
        patch.object(choice, "ask", return_value=0) as asked,
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert bootstrap.ensure_postgres(context)["status"] == "skipped"
    asked.assert_called_once()


def _old_server_names_the_other_way() -> None:
    with TemporaryDirectory() as folder:
        runtime = host(Path(folder), (), (), 17)

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            if "--version" in argv:
                return CompletedProcess(argv, 0, "postgres (PostgreSQL) 17.1", "")
            # No Keychain item: this solet was never set up.
            return CompletedProcess(argv, 1 if argv[0] == "/usr/bin/security" else 0, folder, "")

        (Path(folder) / "extension").mkdir()
        repair = login_repair(replace(runtime, run=run), Path("/Library/PostgreSQL/17/bin"))
        assert "has no pgvector, which orchid needs." in repair, repair
        assert "or: 2 Leave it alone and install a second PostgreSQL just for orchid" in repair and "--second-server" in repair, repair


def _saved_login_stays_with_its_server() -> None:
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)), patch.object(choice, "keychain", return_value="saved-secret"):
        choice.save_choice("orchid", "owner", "saved-secret", 5432)
        sent: list[tuple[list[str], dict[str, str]]] = []

        def run(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
            env = kwargs["env"]
            assert isinstance(env, dict)
            sent.append((argv, env))
            return CompletedProcess(argv, 0, "t", "")

        runtime = replace(host(Path(folder), (), (), 18), run=run)
        with patch("bootstrap_adapter.postgres.client_binary", return_value="psql"):
            assert profile_probe(runtime, PostgresTarget("localhost", 5432, "renamed", "orchid"), "pgvector_ready")
            assert sent[-1][1]["PGPASSWORD"] == "saved-secret" and "owner" in sent[-1][0]
            for host_name, port in (("db.example", 5432), ("localhost", 6000)):
                sent.clear()
                assert profile_probe(runtime, PostgresTarget(host_name, port, "orchid", "orchid"), "pgvector_ready")
                assert all(env.get("PGPASSWORD") != "saved-secret" and "owner" not in argv for argv, env in sent), sent


def _login_test(tools: str) -> None:
    def which(name: str) -> str | None:
        return name if name.startswith(tools) else None

    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("shutil.which", side_effect=which),
            patch("builtins.input", side_effect=["1", "", "1", "limited", "1", "postgres"]),
            patch("getpass.getpass", side_effect=["wrong", "second", "héllo-99"]),
            patch("subprocess.run") as runner,
        ):
            # The first answer is the look without a password, before anyone is asked for one.
            answers = iter([(1, ""), (1, ""), (0, "f"), (0, "t")])

            def fake(argv: list[str], **kwargs: object) -> CompletedProcess[str]:
                assert "héllo-99" not in str(argv)
                if argv[0] == tools + "psql":
                    status, output = next(answers, (1, ""))
                    return CompletedProcess(argv, status, output, "")
                if argv[0] == "/usr/bin/security":
                    if argv[1] == "find-generic-password":
                        return CompletedProcess(argv, 1, "", "")
                    assert argv[1] == "-i"
                    assert "héllo-99" not in str(kwargs["input"])
                    return CompletedProcess(argv, 0, "", "")
                return CompletedProcess(argv, 0 if argv[0] == "/usr/bin/nc" else 1, "", "")

            runner.side_effect = fake
            output = StringIO()
            with redirect_stdout(output), redirect_stderr(output), patch.object(output, "isatty", return_value=True):
                assert choice.ask("orchid") == 0
            assert "héllo-99" not in output.getvalue()
            assert "héllo-99" not in choice.record_path("orchid").read_text()
            assert choice.record_path("orchid").stat().st_mode & 0o777 == 0o600
            with patch.object(choice, "keychain", return_value="héllo-99"):
                assert client_env("orchid")["PGPASSWORD"] == "héllo-99"
                assert client_env("orchid")["PGUSER"] == "postgres"
                assert client_env().get("PGPASSWORD") != "héllo-99"
            _cancel()
        _replace_lost_login()
        _corrupt_record()


def _corrupt_record() -> None:
    choice.record_path("orchid").write_text("{")
    try:
        choice.read_choice("orchid")
    except ValueError as exc:
        assert "orchid.postgres_server.json" in str(exc)
    else:
        raise AssertionError("corrupt record accepted")


def _replace_lost_login() -> None:
    for failure in (ValueError("missing"), ValueError("malformed")):
        with patch.object(choice, "keychain", side_effect=[failure, failure, ""]) as store:
            assert "PGPASSWORD" not in client_env("orchid")
            choice.save_choice("orchid", "replacement", "synthetic", 5432)
            store.assert_called_with("orchid", "add", "synthetic")
            assert "synthetic" not in choice.record_path("orchid").read_text()


def _cancel() -> None:
    with patch("builtins.input", return_value=""):
        assert choice.ask("orchid") == 3


if __name__ == "__main__":
    main()
