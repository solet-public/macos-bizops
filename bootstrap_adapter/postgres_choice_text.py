"""The sentences setup says when only the person can go on. ``postgres_choice`` runs the question."""

import shlex
from pathlib import Path

POSTGRES_APP_WAITS = "Postgres.app is running on this Mac and asks in a window of its own whether setup may connect."
NOT_RUNNING = "PostgreSQL is installed on this Mac but not running."
#: What a Postgres.app says when nobody pressed OK in its window.
UNCONFIRMED_MARK = 'failed to verify "trust" authentication'
_MODULE = "bootstrap_adapter.postgres_choice"
_LEAVE_IT = "2 Leave it alone and install a second PostgreSQL just for"
_SERVER_FACTS = "current_setting('server_version_num')::int / 10000, EXISTS (SELECT FROM pg_available_extensions WHERE name='vector')"
NO_SECOND = "Setup can install no second PostgreSQL: every version Homebrew's pgvector is built for is installed on this Mac already."


def is_question(repair: str) -> bool:
    """Whether a repair sentence means that only the person can go on from here."""
    return _MODULE in repair or repair.startswith(POSTGRES_APP_WAITS)


def _second_command(target: Path, name: str) -> str:
    return f"cd {shlex.quote(str(target))} && python3.13 -m {_MODULE} {name} --second-server"


def _second_line(name: str) -> str:
    return f"2 Leave it alone and install a second PostgreSQL just for {name}, on its own port."


def app_agent_text(target: Path, name: str, refusal: str | None = None) -> str:
    """``refusal`` says why no second server is offered; ``None`` offers it."""
    text = f"{POSTGRES_APP_WAITS} Nobody clicked OK in time. Run the same setup command again and ask the person to click OK in the window that comes, and in each further one."
    if refusal is None:
        return f"{text} If they would rather have a second PostgreSQL installed for {name}, run: {_second_command(target, name)}, then the same setup command again."
    return f"{text} {refusal}".rstrip()


def too_old_text(target: Path, name: str, major: int, refusal: str | None) -> str:
    """A server that cannot be used: the only other way on is a second one."""
    fact = f"PostgreSQL {major} is too old for {name}, which needs 17 or newer."
    if refusal is None:
        return f"{fact} {_second_line(name)} Run: {_second_command(target, name)}. Then run the same setup command again."
    return f"{fact} {refusal}".rstrip()


def no_vector_text(target: Path, name: str, major: int, folder: str, refusal: str | None) -> str:
    fact = f"PostgreSQL {major}{f' ({folder})' if folder else ''} has no pgvector, which {name} needs. Install pgvector into it and run setup again"
    if refusal is None:
        return f"{fact}, or: {_second_line(name)} Run: {_second_command(target, name)}. Then run the same setup command again."
    return f"{fact}. {refusal}".rstrip()


def agent_text(target: Path, name: str, *, running: bool = True, refusal: str | None = None) -> str:
    found = "PostgreSQL is already running on this Mac, but setup could not log in to it." if running else NOT_RUNNING
    start = "" if running else "start it and "
    use = f"{found} The person decides; do not decide for them, and do not ask for a password in this conversation. To use it, they {start}run this in their own Terminal: cd {shlex.quote(str(target))} && python3.13 -m {_MODULE} {name}."
    if refusal is None:
        use += f" To leave it alone and have a second PostgreSQL installed for {name}, run: {_second_command(target, name)}."
    elif refusal:
        use += f" {refusal}"
    return f"{use} Then run the same setup command again."
