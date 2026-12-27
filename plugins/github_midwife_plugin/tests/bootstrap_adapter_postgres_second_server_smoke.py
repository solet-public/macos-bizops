"""The newest PostgreSQL for a fresh Mac, and a server on a port of its own. No live host is touched."""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from bootstrap_adapter_postgres_second_server_support import NAME, Mac
from solet_manager.abandon_host import recorded_port as manager_port
from solet_manager.doctor_postgres_pin_census import profile_target

import bootstrap
from bootstrap_adapter import postgres, routes
from bootstrap_adapter import postgres_choice as choice
from bootstrap_adapter.models import AdapterRuntime, custom_target
from bootstrap_adapter.postgres import postgres_install_actions, postgres_observation, psql_scalar, verify_role_password
from bootstrap_adapter.postgres_choice import record_path, recorded_port
from bootstrap_adapter.postgres_install import write_server_port
from bootstrap_adapter.postgres_server_port import VECTOR_LIST_UNREAD, unused_formula, vector_formulas


def apply_install(app: AdapterRuntime) -> dict[str, Any]:
    request = {"operation_id": "install_postgresql", "phase": "apply", "probe_purpose": None, "request_id": "0" * 8, "name": NAME}
    with patch.object(routes, "result", side_effect=lambda _request, **fields: fields):
        return routes._postgres_install_route(request, app)


def with_mac(check: Callable[[Mac], None], **options: Any) -> None:
    with TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder) / "home"):
        check(Mac(Path(folder) / "brew", **options))


def check_fresh_mac(mac: Mac) -> None:
    """State a: the newest listed major on 5432, Homebrew's pgvector, no question and no record."""
    observed = postgres_observation(mac.runtime())
    assert (observed.formula, observed.port, observed.repair) == ("postgresql@19", 5432, None), observed
    titles = [action["title"] for action in postgres_install_actions(observed)]
    assert titles == ["Install PostgreSQL 19 with Homebrew", "Start the PostgreSQL 19 Homebrew service", "Install pgvector with Homebrew for postgresql@19"], titles
    configure = [action["title"] for action in postgres.postgres_configure_actions(observed, None, NAME)]
    assert configure == ["Start the PostgreSQL 19 Homebrew service"], configure
    applied = apply_install(mac.runtime())
    assert applied["status"] == "applied", applied
    assert mac.commands == [["install", "postgresql@19"], ["services", "start", "postgresql@19"], ["install", "pgvector"]], mac.commands
    assert not record_path(NAME).exists() and mac.conf_port("postgresql@19") == 5432
    assert [item["id"] for item in applied["evidence_items"] if item["id"] == "postgres.port"] == []


def check_unrelated_listener(mac: Mac) -> None:
    """State e: a program that is no PostgreSQL keeps 5432; setup goes to the next free port."""
    observed = postgres_observation(mac.runtime())
    assert (observed.formula, observed.port, observed.port_taken, observed.repair) == ("postgresql@19", 5434, False, None), observed
    title = postgres_install_actions(observed)[0]["title"]
    assert title == "Install PostgreSQL 19 with Homebrew, on port 5434, because another program uses 5432", title
    applied = apply_install(mac.runtime())
    assert applied["status"] == "applied", applied
    # The record stands before the server's first start, and the port is in the new cluster's file by then.
    assert mac.started_with == [("postgresql@19", 5434, True)], mac.started_with
    record = json.loads(record_path(NAME).read_text())
    assert record == {"host": "localhost", "port": 5434, "kind": "second", "formula": "postgresql@19"}, record
    ready = postgres_observation(mac.runtime())
    assert ready.ready and ready.homebrew_managed and (ready.port, ready.repair) == (5434, None), ready
    assert recorded_port(NAME) == 5434


def check_person_server_is_not_a_port_to_take(mac: Mac) -> None:
    """A PostgreSQL on 5432 that only the wire shows is never installed beside."""
    mac.client = False
    for reply, unrelated in ((b"N", False), (b"S", False), (b"E\x00", False), (b"", True), (b"HTTP/1.1 400", True)):
        mac.handshake = reply
        observed = postgres_observation(mac.runtime())
        assert (observed.port != 5432) is unrelated, (reply, observed)


def check_record_decides(mac: Mac) -> None:
    """State g: after setup and a restart every look goes to the recorded port and formula."""
    apply_install(mac.runtime())
    # The person's own older server, its data and its port come back or go away; none of it matters.
    mac.installed.append("postgresql@17")
    mac.make_cluster("postgresql@17", databases=True)
    for person in (True, False):
        if person:
            mac.listening[5432] = "postgresql@17"
        else:
            mac.listening.pop(5432, None)
        observed = postgres_observation(mac.runtime())
        assert (observed.formula, observed.port, observed.ready, observed.repair) == ("postgresql@19", 5434, True, None), (person, observed)
        assert not postgres_install_actions(observed), observed
    del mac.listening[5434]
    mac.listening[5432] = "postgresql@17"
    stopped = postgres_observation(mac.runtime())
    assert (stopped.formula, stopped.ready) == ("postgresql@19", False), stopped
    assert [a["target"] for a in postgres_install_actions(stopped) if a["id"] == "postgres.start_homebrew_service"] == ["homebrew:postgresql@19"]
    mac.commands.clear()
    apply_install(mac.runtime())
    assert mac.commands[0] == ["services", "start", "postgresql@19"] and mac.listening[5434] == "postgresql@19", mac.commands


def check_port_consumers(mac: Mac) -> None:
    """The solet's own settings, the doctor and abandon all look at the recorded port."""
    apply_install(mac.runtime())
    config = mac.root / "target/profile/config/plugins/postgres_state_management_plugin.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"host": "localhost", "port": 5434, "database": NAME, "user": NAME}))
    assert custom_target(mac.runtime()) is None
    config.write_text(json.dumps({"host": "localhost", "port": 5432, "database": NAME, "user": NAME}))
    assert custom_target(mac.runtime()) is not None
    assert profile_target(mac.root, NAME).port == 5434
    assert manager_port(Path.home(), NAME) == "5434"


def check_admin_probes_use_the_recorded_port(mac: Mac) -> None:
    """Where the login and the account differ, the role is probed on the recorded server."""
    apply_install(mac.runtime())
    login, account = "someone@example.test", pwd.getpwuid(os.geteuid()).pw_name
    ports: list[str] = []
    roles: list[str] = []
    stand_in = mac.psql

    def psql(argv: list[str], kwargs: dict[str, object]) -> CompletedProcess[Any]:
        env = kwargs["env"]
        assert isinstance(env, dict)
        ports.append(env["PGPORT"])
        role = argv[argv.index("-U") + 1]
        if env.get("PGPASSWORD") == "deliberately-invalid":
            return CompletedProcess(argv, 2, "", "password authentication failed")
        if role == login:
            return CompletedProcess(argv, 2, "", "role does not exist")
        roles.append(role)
        return stand_in(argv, kwargs)

    binaries: dict[str, str | None] = {"psql": str(mac.root / "opt/postgresql@19/bin/psql")}
    with patch.object(mac, "psql", psql), patch.object(postgres, "_ADMIN_ROLE", login):
        found = psql_scalar(mac.runtime(), database="postgres", statement="SHOW server_version_num", binaries=binaries)
        verify_role_password(mac.runtime(), binaries, None)
    assert found == (True, "190000"), found
    assert set(ports) == {"5433"} and set(roles) == {account}, (ports, roles)


def check_data_keeps_its_port(mac: Mac) -> None:
    """A cluster that holds databases keeps its port, and a second run changes nothing."""
    apply_install(mac.runtime())
    brew = str(mac.root / "bin" / "brew")
    conf = mac.root / "var/postgresql@19/postgresql.conf"
    before = conf.read_text()
    write_server_port(mac.runtime(), brew, "postgresql@19")
    assert conf.read_text() == before
    conf.write_text("#port = 5432\n")
    mac.make_cluster("postgresql@19", databases=True)
    try:
        write_server_port(mac.runtime(), brew, "postgresql@19")
    except RuntimeError as exc:
        assert "already holds databases" in str(exc), exc
    else:
        raise AssertionError("a data folder with databases got a new port")
    assert conf.read_text() == "#port = 5432\n"


def check_unread_list(mac: Mac) -> None:
    """State i: the command is named and nothing is guessed."""
    mac.deps = None
    observed = postgres_observation(mac.runtime())
    assert observed.repair == VECTOR_LIST_UNREAD and "brew deps --include-build pgvector" in observed.repair, observed
    assert not postgres_install_actions(observed)
    applied = apply_install(mac.runtime())
    assert (applied["status"], applied["error_kind"]) == ("blocked", "postgres_binary_unavailable"), applied
    assert not mac.commands and not record_path(NAME).exists(), mac.commands


def check_ordering(mac: Mac) -> None:
    """Newest first, 16 and older left out, and the newest that is not installed yet."""
    mac.deps = "postgresql@18\nlz4\npostgresql@16\npostgresql@19"
    brew = str(mac.root / "bin" / "brew")
    eligible = vector_formulas(mac.runtime(), brew)
    assert eligible is not None and eligible == ("postgresql@19", "postgresql@18"), eligible
    assert unused_formula(eligible, []) == "postgresql@19"
    assert unused_formula(eligible, ["postgresql@19"]) == "postgresql@18"
    assert unused_formula(eligible, ["postgresql@19", "postgresql@18"]) is None
    mac.deps = "lz4"
    assert vector_formulas(mac.runtime(), brew) is None


def check_layer_zero(mac: Mac) -> None:
    """bootstrap.py gives the new cluster its port between the install and the first start."""
    context = Mock()
    context.confirm.return_value = True
    context.run.side_effect = lambda argv, **kwargs: mac.run(argv, **kwargs)
    context.target = mac.root / "target"
    with patch.object(bootstrap, "_resolution_runtime", return_value=mac.runtime()), patch.object(bootstrap, "_brew_executable", return_value=str(mac.root / "bin" / "brew")):
        outcome = bootstrap.ensure_postgres(context)
    assert outcome["status"] == "completed", outcome
    assert mac.started_with == [("postgresql@19", 5433, True)], mac.started_with
    assert "on port 5433, because another program uses 5432" in context.confirm.call_args.args[0]


def ask(mac: Mac, typed: tuple[str, ...] = (), *, second: bool = False, terminal: bool = True) -> tuple[int, str]:
    """Run the person's module against the stand-in Mac; no password may be asked."""
    screen = StringIO()
    with (
        patch("subprocess.run", side_effect=mac.run),
        patch("shutil.which", side_effect=mac.which),
        patch("sys.stdin.isatty", return_value=terminal),
        patch("builtins.input", side_effect=list(typed)),
        patch("getpass.getpass", side_effect=AssertionError("a password was asked")),
        redirect_stdout(screen),
        patch.object(screen, "isatty", return_value=terminal),
    ):
        status = choice.ask(NAME, **({"second": True} if second else {}))
    return status, screen.getvalue()


def persons_server(mac: Mac, major: int = 18, facts: str | None = None) -> None:
    mac.listening[5432] = "person"
    mac.person_program = f"/Library/PostgreSQL/{major}/bin/postgres"
    mac.person_facts = facts


def check_chosen_second(mac: Mac) -> None:
    """State b: answer 2 installs beside the person's server, on the next free port, and writes nothing there."""
    persons_server(mac)
    status, screen = ask(mac, ("2",))
    assert status == 0 and "2  Leave it alone. Setup installs a second PostgreSQL just for orchid" in screen, screen
    record = json.loads(record_path(NAME).read_text())
    assert record == {"host": "localhost", "port": 5434, "kind": "second", "formula": "postgresql@19", "chosen": True}, record
    assert not mac.commands, mac.commands
    observed = postgres_observation(mac.runtime())
    title = postgres_install_actions(observed)[0]["title"]
    assert title == "Install PostgreSQL 19 with Homebrew, on port 5434, just for this solet. The PostgreSQL already on this Mac is left alone", title
    applied = apply_install(mac.runtime())
    assert applied["status"] == "applied", applied
    assert mac.commands == [["install", "postgresql@19"], ["services", "start", "postgresql@19"], ["install", "pgvector"]], mac.commands
    assert mac.started_with == [("postgresql@19", 5434, True)] and mac.listening[5432] == "person", mac.started_with


def check_no_choice_no_server(mac: Mac) -> None:
    """Enter stops, and an unattended run only names the command; neither records nor installs."""
    persons_server(mac)
    assert ask(mac, ("",))[0] == 3
    status, screen = ask(mac, terminal=False)
    assert status == 2 and "postgres_choice orchid --second-server" in screen, screen
    assert not record_path(NAME).exists() and not mac.commands, mac.commands


def check_interrupted(mac: Mac) -> None:
    """State f: an installed server that never started gets its port first, also through bootstrap.py."""
    persons_server(mac)
    assert ask(mac, second=True)[0] == 0
    mac.change(["install", "postgresql@19"])
    context = Mock()
    context.confirm.return_value = True
    context.run.side_effect = lambda argv, **kwargs: mac.run(argv, **kwargs)
    context.target = mac.root / "target"
    with patch.object(bootstrap, "_resolution_runtime", return_value=mac.runtime()), patch.object(bootstrap, "_brew_executable", return_value=str(mac.root / "bin" / "brew")):
        outcome = bootstrap.ensure_postgres(context)
    assert outcome["status"] == "completed" and mac.started_with == [("postgresql@19", 5433, True)], (outcome, mac.started_with)
    again = postgres_observation(mac.runtime())
    # pgvector is bootstrap.py's next step; the server itself is neither installed nor started again.
    assert again.ready and again.port == 5433 and [a["id"] for a in postgres_install_actions(again)] == ["postgres.install_pgvector_formula"], again


def check_next_older_formula(mac: Mac) -> None:
    """State c: the newest is taken, so the next one; with all taken answer 2 is not offered."""
    persons_server(mac)
    mac.installed.append("postgresql@19")
    assert ask(mac, second=True)[0] == 0
    assert json.loads(record_path(NAME).read_text())["formula"] == "postgresql@18"
    record_path(NAME).unlink()
    mac.installed.append("postgresql@18")
    status, screen = ask(mac, second=True)
    assert status == 3 and choice.NO_SECOND in screen and not record_path(NAME).exists(), screen
    status, screen = ask(mac, ("",))
    assert choice.NO_SECOND in screen and "2  Leave it alone" not in screen, screen
    status, screen = ask(mac, terminal=False)
    assert choice.NO_SECOND in screen and "--second-server" not in screen, screen


def check_unusable_server(mac: Mac) -> None:
    """State d: too old or without pgvector gets the question without answer 1, and no password question."""
    for major, facts, words in ((16, None, "PostgreSQL 16 is too old for orchid"), (17, "17|f", "has no pgvector, which orchid needs"), (16, "16|t", "too old for orchid")):
        record_path(NAME).unlink(missing_ok=True)
        persons_server(mac, major, facts)
        status, screen = ask(mac, ("2",))
        assert status == 0 and words in screen and "1  Use it" not in screen, (major, facts, screen)
        assert json.loads(record_path(NAME).read_text())["chosen"] is True
    record_path(NAME).unlink()
    persons_server(mac, 16)
    observed = postgres_observation(mac.runtime())
    assert "too old" in str(observed.repair) and "--second-server" in str(observed.repair), observed
    assert postgres_install_actions(observed) == [] and not mac.commands, mac.commands


def check_solet_set_up_before(mac: Mac) -> None:
    """State h: its server is not running; no second server is offered or installed."""
    mac.previous = True
    persons_server(mac)
    status, screen = ask(mac, second=True)
    assert status == 3 and "was set up before" in screen and not record_path(NAME).exists(), screen
    mac.listening.clear()
    observed = postgres_observation(mac.runtime())
    assert observed.repair and "--second-server" not in observed.repair, observed
    assert not postgres_install_actions(observed) and not mac.commands, mac.commands


def check_setup_adapter_needs_no_solet_name() -> None:
    """The Manager starts setup_adapter without SOLET_NAME."""
    env = {key: value for key, value in os.environ.items() if key != "SOLET_NAME"}
    done = subprocess.run([sys.executable, "-c", "import github_midwife_plugin.setup_adapter"], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def main() -> None:
    check_setup_adapter_needs_no_solet_name()
    with_mac(check_chosen_second, listening={5433: "other"})
    with_mac(check_no_choice_no_server)
    with_mac(check_interrupted)
    with_mac(check_next_older_formula)
    with_mac(check_unusable_server)
    with_mac(check_solet_set_up_before)
    with_mac(check_fresh_mac)
    with_mac(check_unrelated_listener, listening={5432: "other", 5433: "other"})
    with_mac(check_person_server_is_not_a_port_to_take, listening={5432: "other"})
    with_mac(check_record_decides, listening={5432: "other", 5433: "other"})
    with_mac(check_port_consumers, listening={5432: "other", 5433: "other"})
    with_mac(check_admin_probes_use_the_recorded_port, listening={5432: "other"})
    with_mac(check_data_keeps_its_port, listening={5432: "other", 5433: "other"})
    with_mac(check_unread_list)
    with_mac(check_ordering)
    with_mac(check_layer_zero, listening={5432: "other"})
    print("bootstrap_adapter_postgres_second_server: all checks passed")


if __name__ == "__main__":
    main()
