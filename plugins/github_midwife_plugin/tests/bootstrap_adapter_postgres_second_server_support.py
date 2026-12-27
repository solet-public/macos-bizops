"""A stand-in Homebrew Mac for the second-server smoke."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

from bootstrap_adapter.models import AdapterRuntime
from bootstrap_adapter.postgres_choice import record_path

NAME = "orchid"
DEPS = ["deps", "--include-build", "pgvector"]


class Mac:
    """A Homebrew Mac with stand-in services; a server listens where its postgresql.conf says."""

    def __init__(self, root: Path, *, installed: tuple[int, ...] = (), listening: dict[int, str] | None = None) -> None:
        self.root = root
        self.installed = [f"postgresql@{major}" for major in installed]
        self.listening = dict(listening or {})
        self.vector = False
        self.deps: str | None = "postgresql@18\npostgresql@19"
        self.commands: list[list[str]] = []
        self.started_with: list[tuple[str, int, bool]] = []
        self.handshake = b""
        self.client = True
        #: Another maker's server on 5432: its program, and what a login without a password prints.
        self.person_program: str | None = None
        self.person_facts: str | None = None
        self.previous = False
        for formula in self.installed:
            self.make_cluster(formula)

    def make_cluster(self, formula: str, *, databases: bool = False) -> Path:
        tools = self.root / "opt" / formula / "bin"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "pg_config").touch(mode=0o755)
        data = self.root / "var" / formula
        (data / "base" / ("16384" if databases else "1")).mkdir(parents=True, exist_ok=True)
        (data / "PG_VERSION").write_text(formula.partition("@")[2])
        if not (data / "postgresql.conf").exists():
            (data / "postgresql.conf").write_text("#port = 5432\n")
        return data

    def conf_port(self, formula: str) -> int:
        lines = (self.root / "var" / formula / "postgresql.conf").read_text().splitlines()
        return next((int(line.split("=")[1]) for line in lines if line.startswith("port =")), 5432)

    def serving(self, port: int) -> str | None:
        owner = self.listening.get(port)
        return owner if owner and owner.startswith("postgresql@") else None

    def which(self, name: str) -> str | None:
        if name in ("brew", "/opt/homebrew/bin/brew"):
            return str(self.root / "bin" / "brew")
        tool = Path(name)
        if self.person_program and tool.parent == Path(self.person_program).parent:
            return name
        if tool.is_absolute():
            return name if self.client and tool.parent.parent.name in self.installed else None
        return None

    def runtime(self) -> AdapterRuntime:
        return AdapterRuntime(self.run, self.which, lambda: datetime.now(UTC), NAME, self.root / "target")

    def run(self, argv: list[str], **kwargs: object) -> CompletedProcess[Any]:
        tool = Path(argv[0]).name
        if tool == "brew":
            return self.brew(argv)
        handler: Callable[[list[str], dict[str, object]], CompletedProcess[Any]] | None = {
            "nc": self.nc,
            "pg_isready": self.pg_isready,
            "lsof": self.lsof,
            "launchctl": self.launchctl,
            "psql": self.psql,
            "ps": self._ps,
            "postgres": self._version,
            "security": self._security,
        }.get(tool)
        if handler:
            return handler(argv, kwargs)
        return CompletedProcess(argv, 1, "", "")

    def brew(self, argv: list[str]) -> CompletedProcess[str]:
        rest = argv[1:]
        if rest[:1] in (["install"], ["services"]) and rest[:2] != ["install", "--dry-run"]:
            self.change(rest)
            return CompletedProcess(argv, 0, "", "")
        output, status = self.answer(rest)
        return CompletedProcess(argv, status, output, "")

    def answer(self, rest: list[str]) -> tuple[str, int]:
        """The read-only Homebrew commands."""
        output, status = "", 0
        if rest == ["--version"]:
            output = "Homebrew 7.0"
        elif rest == ["list", "--formula"]:
            output = "\n".join((*self.installed, *(("pgvector",) if self.vector else ())))
        elif rest == ["--prefix"]:
            output = str(self.root)
        elif rest[:1] == ["--prefix"]:
            output = str(self.root / "opt" / rest[1])
        elif rest == DEPS:
            output, status = (self.deps, 0) if self.deps is not None else ("", 1)
        elif rest[:2] == ["install", "--dry-run"]:
            output = f"==> Would install 1 formula:\n{rest[2]}\n"
        return output, status

    def change(self, rest: list[str]) -> None:
        """The commands that change the Mac, recorded in order."""
        self.commands.append(rest)
        if rest[0] == "services":
            port = self.conf_port(rest[2])
            self.started_with.append((rest[2], port, record_path(NAME).exists()))
            self.listening.setdefault(port, rest[2])
        elif rest[1] == "pgvector":
            self.vector = True
        else:
            self.installed.append(rest[1])
            self.make_cluster(rest[1])

    def _ps(self, argv: list[str], _kwargs: dict[str, object]) -> CompletedProcess[str]:
        return CompletedProcess(argv, 0 if self.person_program else 1, self.person_program or "", "")

    def _version(self, argv: list[str], _kwargs: dict[str, object]) -> CompletedProcess[str]:
        major = Path(argv[0]).parent.parent.name
        return CompletedProcess(argv, 0, f"postgres (PostgreSQL) {major}.1", "")

    def _security(self, argv: list[str], _kwargs: dict[str, object]) -> CompletedProcess[str]:
        return CompletedProcess(argv, 0 if self.previous else 1, "", "")

    def nc(self, argv: list[str], kwargs: dict[str, object]) -> CompletedProcess[Any]:
        if "input" in kwargs and kwargs["input"] is not None:
            return CompletedProcess(argv, 0, self.handshake, b"")
        return CompletedProcess(argv, 0 if int(argv[-1]) in self.listening else 1, "", "")

    def pg_isready(self, argv: list[str], _kwargs: dict[str, object]) -> CompletedProcess[str]:
        port = int(argv[argv.index("-p") + 1])
        return CompletedProcess(argv, 0 if self.serving(port) or self.listening.get(port) == "person" else 2, "", "")

    def lsof(self, argv: list[str], _kwargs: dict[str, object]) -> CompletedProcess[str]:
        port = int(argv[2].partition(":")[2])
        return CompletedProcess(argv, 0, "p321\n" if self.serving(port) else "p999\n", "")

    def launchctl(self, argv: list[str], _kwargs: dict[str, object]) -> CompletedProcess[str]:
        formula = argv[-1].rsplit(".", 1)[-1]
        running = formula in self.listening.values()
        return CompletedProcess(argv, 0 if running else 1, "pid = 321\n" if running else "", "")

    def _person_login(self, argv: list[str]) -> CompletedProcess[str]:
        """A login without a password: refused, unless the server is open and tells its facts."""
        if self.person_facts:
            return CompletedProcess(argv, 0, self.person_facts, "")
        return CompletedProcess(argv, 2, "", "could not connect")

    def psql(self, argv: list[str], kwargs: dict[str, object]) -> CompletedProcess[str]:
        env = kwargs.get("env")
        port = int(env["PGPORT"]) if isinstance(env, dict) else 5432
        if "--version" in argv:
            return CompletedProcess(argv, 0, "psql (PostgreSQL) 19.0", "")
        formula = self.serving(port)
        if formula is None and self.listening.get(port) == "person":
            return self._person_login(argv)
        if formula is None:
            return CompletedProcess(argv, 2, "", "could not connect")
        return CompletedProcess(argv, 0, self._value(formula, argv[-1]), "")

    def _value(self, formula: str, sql: str) -> str:
        """What the serving stand-in prints for one statement."""
        output = ""
        if sql == "SHOW server_version_num":
            output = str(int(formula.partition("@")[2]) * 10000)
        elif sql == "SHOW data_directory":
            output = str(self.root / "var" / formula)
        elif "pg_available_extensions" in sql:
            output = "1" if self.vector else ""
        elif "rolsuper" in sql:
            output = "t"
        return output
