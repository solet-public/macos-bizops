"""The made-up home folder and the host double that the ``solet abandon`` smoke drives ``cli.run`` with."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from solet_manager import abandon_host, cli, create_execution, host_option_binding  # noqa: E402
from solet_manager.abandon_host import AbandonHost  # noqa: E402
from solet_manager.config import load_create_config  # noqa: E402
from solet_manager.errors import StateConflictError  # noqa: E402
from solet_manager.host_platform import HostPlatform  # noqa: E402
from solet_manager.models import CommandResult, JsonValue  # noqa: E402
from solet_manager.paths import ManagerPaths  # noqa: E402
from solet_manager.registry import InstanceRegistry  # noqa: E402
from solet_manager.state_io import instance_lock  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
for _source in (REPO, REPO / "plugins" / "github_midwife_plugin" / "src", REPO / "plugins" / "macos_vault_plugin" / "src"):
    sys.path.append(str(_source))
os.environ.setdefault("SOLET_NAME", "abandon-smoke")


CONTRACTS = REPO / "plugins" / "github_midwife_plugin" / "knowledge_base"
_DECISIONS: dict[str, object] = {"embeddings_implementation": "lm_studio", "inference_implementation": "lm_studio", "execution_topology": "solo", "session_sources": []}
_DATES = 'keychain: "x"\n    "cdat"<timedate>=0x32  "20260101000000Z\\000"\n    "mdat"<timedate>=0x32  "%s\\000"\n'
_MUTATIONS = ("bootout", "delete")
checks = [0]


def check(condition: bool, label: str) -> None:
    checks[0] += 1
    if not condition:
        raise AssertionError(label)


def refused(action: Callable[[], object], fragment: str, label: str) -> StateConflictError:
    try:
        action()
    except StateConflictError as error:
        check(fragment in f"{error} {error.repair}", f"{label}: {error} / {error.repair}")
        return error
    raise AssertionError(f"{label}: not refused")


class KilledError(Exception):
    pass


def completed(code: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess((), code, stdout, stderr)


class Host:
    """What launchd, the process table, the health question, PostgreSQL and the Keychain would answer."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.jobs: dict[str, tuple[int | None, str]] = {}
        self.processes: list[tuple[int, str]] = []
        self.health_code: int | None = None
        self.unreadable: str | None = None
        self.roles: set[str] = set()
        self.databases: set[str] = set()
        self.keychain: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, ...]] = []
        self.on_call: Callable[[], None] | None = None

    def launchctl(self, arguments: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        self.calls.append(("launchctl", *arguments))
        label = arguments[1].split("/")[-1]
        if arguments[0] == "bootout":
            del self.jobs[label]
            if label.endswith(".router"):  # A router unlinks its socket as it stops.
                (self.home / ".ananta" / "runtime" / f"{label.split('.')[2]}.router.sock").unlink(missing_ok=True)
            return completed(0)
        if self.on_call is not None:
            self.on_call()
        if self.unreadable == "launchd":
            return completed(1)
        if label not in self.jobs:
            return completed(113)
        pid, program = self.jobs[label]
        pid_line = "" if pid is None else f"\tpid = {pid}\n"
        return completed(0, f"gui/501/{label} = {{\n\tprogram = {program}\n{pid_line}}}\n")

    def ps(self, _timeout: int) -> subprocess.CompletedProcess[str]:
        if self.unreadable == "ps":
            return completed(1)
        return completed(0, "".join(f"{pid} Mon Jan 1 00:00:00 2026 {command}\n" for pid, command in self.processes))

    def health(self, _target: Path, _name: str) -> subprocess.CompletedProcess[str] | None:
        if self.unreadable == "health":
            raise subprocess.TimeoutExpired("health", 30)
        return None if self.health_code is None else completed(self.health_code)

    def psql(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        self.calls.append(("psql", *argv))
        name = re.findall(r"rolname='([^']+)'", argv[-1])[0]
        return completed(0, f"{int(name in self.roles)}|{int(name in self.databases)}\n")

    def read_keychain(self, service: str, account: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(("read", service, account))
        date = self.keychain.get((service, account))
        return completed(44) if date is None else completed(0, _DATES % date)

    def delete_keychain(self, service: str, account: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(("delete", service, account))
        del self.keychain[(service, account)]
        return completed(0)

    def seams(self) -> AbandonHost:
        return AbandonHost(home=self.home, uid=501, launchctl=self.launchctl, ps=self.ps, health=self.health, find_psql=lambda: "/stub/psql", psql=self.psql, read_keychain=self.read_keychain, delete_keychain=self.delete_keychain, sleep=lambda _seconds: None)

    def mutations(self) -> list[tuple[str, ...]]:
        return [call for call in self.calls if call[0] == "delete" or (call[0] == "launchctl" and call[1] in _MUTATIONS)]


class World:
    """One made-up home folder with a Manager home inside it."""

    def __init__(self, root: Path, template: Path) -> None:
        self.home = root / "home"
        self.template = template
        self.manager = self.home / "manager"
        self.host = Host(self.home)
        for folder in ("Library/LaunchAgents", ".local/bin", ".ananta/runtime", ".ananta/releases", "Solets"):
            (self.home / folder).mkdir(parents=True)
        self.paths = ManagerPaths.resolve(explicit_home=self.manager, home=self.home)
        self.seed = root / "seed.lock.json"
        commit = subprocess.run(("git", "-C", str(template), "rev-parse", "HEAD"), capture_output=True, text=True, check=True).stdout.strip()
        self.seed.write_text(
            json.dumps({"schema_version": 1, "repository": "https://github.com/solet-public/macos-bizops.git", "release_tag": "release-2026-08-20", "commit": commit, "tree_hash": "b" * 40, "profile": "macos-bizops", "archive_sha256": "c" * 64}),
            encoding="utf-8",
        )
        os.environ["HOME"] = str(self.home)
        host_option_binding.read_host_platform = lambda: HostPlatform("26.0", "arm64", None, lm_studio=True)
        abandon_host.real_host = self.host.seams

    def target(self, name: str) -> Path:
        return self.home / "Solets" / name

    def journal(self, name: str) -> None:
        """The journal and row exactly as ``create`` publishes them."""
        config = load_create_config(config_path=None, flag_name=name, flag_target=self.target(name), flag_autostart=True, flag_decisions=cast(dict[str, JsonValue], _DECISIONS), home=self.home)
        with instance_lock(self.paths.lock_path(name)):
            create_execution._load_or_create_transaction(
                paths=self.paths,
                contract_directory=CONTRACTS,
                seed_lock_path=self.seed,
                registry=InstanceRegistry(self.paths.registry_path, maintenance_inventory_path=self.paths.maintenance_inventory_path, registry_lock_path=self.paths.registry_lock_path),
                config=config,
                approved_fingerprint="sha256:" + "a" * 64,
                selections=dict(config.decisions),
                decision_source="flag",
                sources=dict(config.decision_sources),
            )

    def folder(self, name: str) -> None:
        shutil.copytree(self.template, self.target(name))

    def start_files(self, name: str, *, loaded: bool = True) -> None:
        target = self.target(name)
        for label in (f"local.solet.{name}", f"local.solet.{name}.router"):
            program = f"{target}/.venv/bin/python3"
            (self.home / "Library" / "LaunchAgents" / f"{label}.plist").write_bytes(f'<?xml version="1.0"?><plist version="1.0"><dict><key>ProgramArguments</key><array><string>{program}</string></array></dict></plist>'.encode())
            if loaded:
                self.host.jobs[label] = (None, program)

    def keys(self, name: str) -> None:
        for service, account in ((f"{name}-vault", "master-key"), (f"{name}-vault", "recovery-key"), (f"{name}.postgres_state_management_plugin", "db_password")):
            self.host.keychain[(service, account)] = "20260101000000Z"

    def files(self, name: str) -> None:
        target = self.target(name)
        (self.home / ".local" / "bin" / name).symlink_to(target / "client" / "bin" / name)
        with (self.home / ".zshrc").open("a", encoding="utf-8") as handle:
            handle.write(f"# mine\n# BEGIN SOLET {name} v0123abcd\nsource {target}/client/{name}.zsh\n# END SOLET {name}\n# after\n")
        runtime = self.home / ".ananta" / "runtime"
        (runtime / name).mkdir()
        for suffix in ("bridge.port", "router.port", "router.sock", "draining"):
            (runtime / f"{name}.{suffix}").write_text(suffix, encoding="utf-8")
        (self.home / ".ananta" / "releases" / name).mkdir()

    def full(self, name: str) -> None:
        self.journal(name)
        self.folder(name)
        self.start_files(name)
        self.keys(name)
        self.files(name)
        self.host.roles.add(name)
        self.host.databases.add(name)

    def run(self, *arguments: str) -> CommandResult:
        return cli.run(["--home", str(self.manager), *arguments, "--json"])

    def preview(self, name: str) -> CommandResult:
        return self.run("abandon", name, "--dry-run")

    def yes(self, name: str, fingerprint: str) -> CommandResult:
        return self.run("abandon", name, "--yes", "--approval-fingerprint", fingerprint)

    def abandon(self, name: str) -> CommandResult:
        return self.yes(name, str(self.preview(name).data["approval_fingerprint"]))

    def listed(self, name: str) -> bool:
        return InstanceRegistry(self.paths.registry_path).get(name) is not None

    def create_preview(self, name: str, session_sources: str) -> CommandResult:
        return cli.run(
            [
                "--home",
                str(self.manager),
                "--contract-dir",
                str(CONTRACTS),
                "--seed-lock",
                str(self.seed),
                "create",
                name,
                "--target",
                str(self.target(name)),
                "--decision",
                "embeddings_implementation=lm_studio",
                "--decision",
                "inference_implementation=lm_studio",
                "--decision",
                "execution_topology=solo",
                "--decision",
                f"session_sources={session_sources}",
                "--dry-run",
                "--json",
            ]
        )

    def snapshot(self) -> dict[str, str]:
        """Every path below the home, with what it holds or where it links."""
        found: dict[str, str] = {}
        for path in sorted(self.home.rglob("*")):
            relative = str(path.relative_to(self.home))
            if path.is_symlink():
                found[relative] = f"link {path.readlink()}"
            elif path.is_file():
                found[relative] = path.read_bytes().decode("utf-8", "replace")
            else:
                found[relative] = "folder"
        return found


def state(world: World) -> tuple[object, ...]:
    """Everything an abandon could change; the Manager's own approval record is not part of it."""
    host = world.host
    files = {path: value for path, value in world.snapshot().items() if not path.startswith("manager/state/transactions/abandoned")}
    return files, dict(host.jobs), dict(host.keychain), set(host.roles), set(host.databases), host.mutations()


def _stripped(text: str, world: World) -> str:
    """A snapshot path or content without what differs between two runs: the home, stamps, generations and times."""
    text = text.replace(str(world.home), "~")
    text = re.sub(r"\d{14}-[0-9a-f]{8}", "STAMP", text)
    return re.sub(r"(legacy-)?[0-9a-f]{32,64}|\d{4}-\d\d-\d\dT[0-9:.+Z-]+|[0-9a-f]{8}-[0-9a-f-]{27}", "X", text)


def comparable(world: World) -> dict[str, str]:
    skip = ("manager/state/transactions/abandoned/", "manager/state/locks/", "Solets/")
    return {_stripped(path, world): _stripped(value, world) for path, value in world.snapshot().items() if not path.startswith(skip) or "host-state" in path}


class Lab:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.template = root / "template"
        (self.template / "client" / "bin").mkdir(parents=True)
        (self.template / "client" / "bin" / "x").write_text("x", encoding="utf-8")
        for command in (("init", "-q"), ("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")):
            subprocess.run(("git", "-C", str(self.template), *command), check=True, capture_output=True)
        self.count = 0

    def world(self) -> World:
        self.count += 1
        root = self.root / f"w{self.count}"
        root.mkdir()
        return World(root, self.template)
