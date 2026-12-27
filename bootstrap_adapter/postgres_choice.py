"""Terminal-only PostgreSQL administrator choice. Keep the venv reader in credential_seed aligned."""

import base64
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .models import AdapterRuntime
from .postgres_choice_text import _LEAVE_IT, _SERVER_FACTS, NOT_RUNNING, POSTGRES_APP_WAITS, UNCONFIRMED_MARK, agent_text, is_question, no_vector_text, too_old_text
from .postgres_choice_text import NO_SECOND as NO_SECOND
from .postgres_choice_text import app_agent_text as app_agent_text


def client_env(name: str | None = None) -> dict[str, str]:
    """Name the endpoint. libpq lets PGHOSTADDR or a service entry override PGHOST."""
    kept = {key: value for key, value in os.environ.items() if key not in ("PGHOSTADDR", "PGSERVICE")}
    choice = read_choice(name) if name else None
    if choice and name and choice["kind"] == "existing":
        kept["PGUSER"] = str(choice["admin"])
        try:
            kept["PGPASSWORD"] = keychain(name, "find")
        except ValueError:
            kept.pop("PGPASSWORD", None)
            kept["PGPASSFILE"] = os.devnull
    return {**kept, "PGHOST": "localhost", "PGPORT": str(choice["port"]) if choice else "5432"}


def record_path(name: str) -> Path:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name):
        raise ValueError("Invalid solet name")
    return Path.home() / ".ananta" / "runtime" / f"{name}.postgres_server.json"


def _valid_port(port: object) -> bool:
    return type(port) is int and 1 <= port <= 65535


def _valid_record(choice: object) -> bool:
    """A server the person gave a login for, or one setup installed on a port of its own."""
    if not isinstance(choice, dict) or choice.get("host") != "localhost" or not _valid_port(choice.get("port")):
        return False
    if choice.get("kind") == "second":
        return re.fullmatch(r"postgresql@\d+", str(choice.get("formula"))) is not None
    return choice.get("kind") == "existing" and isinstance(choice.get("admin"), str) and bool(choice["admin"])


def recorded_port(name: str) -> int:
    """The port of this solet's server: the record's, or 5432 without a record."""
    choice = read_choice(name)
    return int(choice["port"]) if choice else 5432


def read_choice(name: str) -> dict[str, str | int] | None:
    path = record_path(name)
    try:
        with path.open(encoding="utf-8") as stream:
            raw = stream.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot read {path}") from exc
    try:
        choice = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid PostgreSQL choice in {path}") from exc
    if not _valid_record(choice):
        raise ValueError(f"Invalid PostgreSQL choice in {path}")
    return choice


def keychain(name: str, action: str, password: str = "") -> str:
    record_path(name)
    args = ["-s", f"{name}.postgres_server_login", "-a", "password"]
    if action == "add":
        encoded = base64.b64encode(password.encode()).decode()
        result = subprocess.run(["/usr/bin/security", "-i"], input=f'add-generic-password -U -s {name}.postgres_server_login -a password -w "{encoded}"\n', capture_output=True, text=True)
    else:
        result = subprocess.run(["/usr/bin/security", f"{action}-generic-password", *args, *(["-w"] if action == "find" else [])], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"Cannot {action} the PostgreSQL login for {name} in Keychain")
    return base64.b64decode(result.stdout.strip(), validate=True).decode() if action == "find" else ""


def save_choice(name: str, user: str, password: str, port: int) -> None:
    path = record_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    previous = read_choice(name)
    try:
        old = keychain(name, "find") if previous else None
    except ValueError:
        # An unavailable password cannot be used for rollback.
        old = None
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as temp:
        json.dump({"host": "localhost", "port": port, "admin": user, "kind": "existing"}, temp)
    try:
        keychain(name, "add", password)
        try:
            os.replace(temp.name, path)
        except OSError:
            keychain(name, "delete") if old is None else keychain(name, "add", old)
            raise
    finally:
        Path(temp.name).unlink(missing_ok=True)


def save_second(name: str, port: int, formula: str, *, chosen: bool = False) -> None:
    """Record a server setup installs on its own port, before that server first starts."""
    path = record_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as temp:
        # ``chosen`` marks a server the person asked for beside one of their own.
        record = {"host": "localhost", "port": port, "kind": "second", "formula": formula, **({"chosen": True} if chosen else {})}
        json.dump(record, temp)
    try:
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def ask(name: str, *, second: bool = False) -> int:
    import shutil
    from datetime import datetime

    runtime = AdapterRuntime(subprocess.run, shutil.which, datetime.now, name, Path.cwd())
    if second:
        return _choose_second(runtime)
    port = recorded_port(name)
    running = _answers(port)
    if not all((sys.stdin.isatty(), sys.stdout.isatty())):
        print(agent_text(Path.cwd(), name, running=running, refusal=_refusal(runtime)))
        return 2
    if not running:
        answer = _wait_for_start(runtime, port)
        if answer != "1":
            return _choose_second(runtime) if answer == "2" else 3
    return _use_it(runtime, port, started=not running)


def _refusal(runtime: AdapterRuntime) -> str | None:
    from .postgres_compatibility import second_server_choice

    return second_server_choice(runtime)[1]


def _choose_second(runtime: AdapterRuntime) -> int:
    """Record the person's choice; setup installs the server on its next run."""
    from .postgres_compatibility import second_server_choice
    from .postgres_server_port import VECTOR_LIST_UNREAD, free_port, second_record
    from .protocol import resolve_brew_executable

    name = runtime.name
    record = second_record(name)
    if record:
        print(f"A second PostgreSQL is already chosen for {name}, on port {record['port']}. Run the same setup command again.")
        return 0
    brew = resolve_brew_executable(runtime)
    formula, refusal = second_server_choice(runtime, brew)
    if refusal is not None:
        print(refusal or f"{name} was set up before, so setup installs no second PostgreSQL for it. Start the server that holds its data and run setup again.")
        return 3
    if not brew:
        print("A second PostgreSQL is installed with Homebrew. Install Homebrew and run this again.")
        return 3
    port = free_port(runtime)
    if formula is None or port is None:
        print(VECTOR_LIST_UNREAD if formula is None else "No free port from 5433 was found for a second PostgreSQL.")
        return 3
    replaced = read_choice(name)
    save_second(name, port, formula, chosen=True)
    if replaced:
        # The login saved for the other server is of no more use; abandon also removes it.
        subprocess.run(["/usr/bin/security", "delete-generic-password", "-s", f"{name}.postgres_server_login", "-a", "password"], capture_output=True, text=True)
    print(f"Setup installs PostgreSQL {formula.partition('@')[2]} just for {name}, on port {port}. The PostgreSQL already on this Mac is left alone. Run the same setup command again.")
    return 0


def _use_it(runtime: AdapterRuntime, port: int, *, started: bool) -> int:
    """Answer 1 for a server that now listens: find out what it asks for."""
    from .postgres_compatibility import listener_directory, listener_tools, login_repair, path_postgres_binaries

    client = listener_tools(runtime, path_postgres_binaries(runtime))["psql"]
    if not client:
        print("Install PostgreSQL client tools, add their bin folder to PATH and run setup again.")
        return 2
    directory = listener_directory(runtime)
    app = bool(directory and "Postgres.app" in directory.parts)
    if app:
        print("Postgres.app may show a window asking whether setup may connect. Click OK in it.")
    status, output = _probe(client, port)
    if status == "open":
        return _usable(runtime, directory, output)
    if app and status == "unconfirmed":
        return _click(runtime, port, client, directory)
    repair = login_repair(runtime, directory)
    return _after_refusal(runtime, port, client, directory, repair, settled=(app or started) and not is_question(repair))


def _after_refusal(runtime: AdapterRuntime, port: int, client: str, directory: Path | None, repair: str, *, settled: bool) -> int:
    """A refused login: the files can already rule the server out, else the password is asked."""
    if _LEAVE_IT in repair:
        return _only_second(runtime, repair)
    if settled:
        print(repair)
        return 3
    return _password_question(runtime, port, client, directory)


def _usable(runtime: AdapterRuntime, directory: Path | None, output: str) -> int:
    """What a login shows about a server can still rule it out."""
    blocked = _server_block(runtime, directory, output.split("|"))
    return _only_second(runtime, blocked) if blocked else 0


def _server_block(runtime: AdapterRuntime, directory: Path | None, facts: list[str]) -> str | None:
    """The sentence for a server too old or without pgvector, from ``[major, has pgvector]``."""
    from .postgres_compatibility import independent_vector
    from .protocol import resolve_brew_executable

    if len(facts) != 2 or not facts[0].isdecimal():
        return None
    major, vector = int(facts[0]), facts[1] == "t"
    folder = str(directory.parent) if directory else ""
    if major < 17:
        return too_old_text(runtime.target, runtime.name, major, _refusal(runtime))
    if vector:
        return None
    if major > 17:
        carried, repair = independent_vector(runtime, {}, resolve_brew_executable(runtime), major)
        if carried or not repair or "brew upgrade" in repair:
            return None
    return no_vector_text(runtime.target, runtime.name, major, folder, _refusal(runtime))


def _only_second(runtime: AdapterRuntime, sentence: str) -> int:
    if _LEAVE_IT not in sentence:
        print(sentence)
        return 3
    print(sentence.split(" Run: ")[0])
    answer = input("2, or Enter to stop (nothing has been changed): ").strip()
    return _choose_second(runtime) if answer == "2" else 3


def _answers(port: int) -> bool:
    """Whether anything listens. No login, so no Postgres.app window."""
    return subprocess.run(["/usr/bin/nc", "-z", "-G", "2", "localhost", str(port)], capture_output=True, text=True).returncode != 1


def _menu(refusal: str | None, name: str) -> str:
    """Print the second answer, or why there is none, and return the prompt."""
    if refusal is None:
        print(f"  2  Leave it alone. Setup installs a second PostgreSQL just for {name}, on its own port.")
        return "1, 2, or Enter to stop (nothing has been changed): "
    if refusal:
        print(f"  {refusal}")
    return "1, or Enter to stop (nothing has been changed): "


def _answer(prompt: str) -> str:
    """ "1", "2" where it was offered, else "" for stop."""
    typed = input(prompt).strip()
    return typed if typed == "1" or (typed == "2" and " 2," in prompt) else ""


def _wait_for_start(runtime: AdapterRuntime, port: int) -> str:
    print(NOT_RUNNING)
    print("  1  Use it. Start it first, then press 1.")
    prompt = _menu(_refusal(runtime), runtime.name)
    while (answer := _answer(prompt)) == "1":
        if _answers(port):
            return answer
        print("PostgreSQL is still not running. Start it first, then press 1.")
    return answer


def _client_env(port: int, user: str | None = None, password: str | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(PGHOST="localhost", PGPORT=str(port))
    if user is not None:
        env.update(PGUSER=user, PGPASSWORD=password or "")
    return env


def _probe(client: str, port: int) -> tuple[str, str]:
    """One login without a password: open, a Postgres.app window nobody clicked, or refused."""
    try:
        result = subprocess.run([client, "-X", "-w", "-d", "postgres", "-Atc", f"SELECT {_SERVER_FACTS}"], capture_output=True, text=True, env=_client_env(port), timeout=65)
    except subprocess.TimeoutExpired:
        return "unconfirmed", ""
    if not result.returncode:
        return "open", result.stdout.strip()
    return ("unconfirmed" if UNCONFIRMED_MARK in result.stderr else "refused"), ""


def _click(runtime: AdapterRuntime, port: int, client: str, directory: Path | None) -> int:
    print(f"{POSTGRES_APP_WAITS} Nobody clicked OK.")
    print("  1  Use it. The window comes again; click OK in it.")
    prompt = _menu(_refusal(runtime), runtime.name)
    while (answer := _answer(prompt)) == "1":
        status, output = _probe(client, port)
        if status == "open":
            return _usable(runtime, directory, output)
        if status == "refused":
            return _password_question(runtime, port, client, directory)
        print("Nobody clicked OK.")
    return _choose_second(runtime) if answer == "2" else 3


def _password_question(runtime: AdapterRuntime, port: int, client: str, directory: Path | None) -> int:
    print("PostgreSQL is already running on this Mac, but setup could not log in to it.")
    location = f" ({directory.parent})" if directory else ""
    print(f"Found: PostgreSQL on port {port}{location}.")
    print("  1  Use it. You give a user name and password that may create databases.")
    prompt = _menu(_refusal(runtime), runtime.name)
    return _login(runtime, port, client, directory, prompt)


def _login(runtime: AdapterRuntime, port: int, client: str, directory: Path | None, prompt: str) -> int:
    name = runtime.name
    while (answer := _answer(prompt)) == "1":
        user = input("User name [postgres]: ").strip() or "postgres"
        password = getpass.getpass("Password (not shown): ")
        result = subprocess.run([client, "-X", "-w", "-d", "postgres", "-Atc", f"SELECT rolsuper, {_SERVER_FACTS} FROM pg_roles WHERE rolname=current_user"], capture_output=True, text=True, env=_client_env(port, user, password), timeout=65)
        administrator, _, facts = result.stdout.strip().partition("|")
        if result.returncode:
            print("That user name and password were not accepted. Try again, or press Enter to go back.")
        elif administrator != "t":
            print(f"{user} can log in but may not create databases and extensions. Give an administrator's login (usually postgres), or press Enter to go back.")
        elif blocked := _server_block(runtime, directory, facts.split("|")):
            return _only_second(runtime, blocked)
        else:
            save_choice(name, user, password, port)
            print(f"Logged in. The password is kept in your Keychain, for {name} only.")
            return 0
    return _choose_second(runtime) if answer == "2" else 3


if __name__ == "__main__":
    try:
        sys.exit(ask(sys.argv[1], second=sys.argv[2:] == ["--second-server"]))
    except (EOFError, KeyboardInterrupt):
        sys.exit(3)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"Cannot complete PostgreSQL login: {error}", file=sys.stderr)
        sys.exit(2)
