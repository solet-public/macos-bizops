"""Check the supported PostgreSQL minimum and distinguish an unreadable server from an older one."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from solet_manager import doctor_postgres_pin_census as census  # noqa: E402
from solet_manager.doctor_postgres_pin_census import (  # noqa: E402
    _REQUIRED_POSTGRES_MAJOR,
    collect_postgres_pin_advisories,
    missing_vector_repair,
)
from solet_manager.models import InstanceRecord, JsonValue  # noqa: E402
from solet_manager.postgres_tools import ToolHost, find_serving_psql  # noqa: E402

_PIN_ID = "doctor::postgres_major_pin_v1"

_checks = 0


def _check(condition: bool, message: str) -> None:
    global _checks
    _checks += 1
    if not condition:
        raise AssertionError(f"red: {message}")


class FakeMac:
    """A Mac that exists only in ``root``: installed client tools, one server, and every command run on it.

    Other smokes use it too.  Nothing is executed and no port is opened.
    """

    def __init__(self, root: Path, version_num: int = 190001) -> None:
        self.root = root / "a Mac with spaces"
        self.version_num = version_num
        self.later: list[int] = []
        self.majors: dict[str, int] = {}
        self.listener: Path | None = None
        self.listener_hidden = False
        self.path_psql: Path | None = None
        self.refuses_login = False
        self.calls: list[tuple[str, ...]] = []

    def install(self, place: str, major: int) -> Path:
        folders = {
            "app": f"Applications/Postgres.app/Contents/Versions/{major}",
            "edb": f"Library/PostgreSQL/{major}",
            "brew": f"opt/homebrew/opt/postgresql@{major}",
            "intel": f"usr/local/opt/postgresql@{major}",
            "stale": f"stale {major}",
        }
        folder = self.root / folders[place] / "bin"
        folder.mkdir(parents=True)
        for program in ("psql", "dropdb", "dropuser"):
            (folder / program).touch(mode=0o755)
        self.majors[str(folder / "psql")] = major
        return folder / "psql"

    def tools(self) -> ToolHost:
        return ToolHost(
            which=lambda name: str(self.path_psql) if name == "psql" and self.path_psql else None,
            run=self.run,
            app_root=self.root / "Applications/Postgres.app/Contents/Versions",
            edb_root=self.root / "Library/PostgreSQL",
            brew_prefixes=(self.root / "opt/homebrew", self.root / "usr/local"),
        )

    def run(self, argv: tuple[str, ...], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
        del env
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, *self._answer(argv))

    def _answer(self, argv: tuple[str, ...]) -> tuple[int, str, str]:
        if argv[0] == "/usr/sbin/lsof":
            return (0, "p11\n", "") if self.listener and not self.listener_hidden else (1, "", "")
        if argv[0] == "/bin/ps":
            return 0, f"{self.listener}\n" if self.listener else "", ""
        if argv[-1] == "--version":
            return 0, f"psql (PostgreSQL) {self.majors[argv[0]]}.1 (Homebrew)\n", ""
        if self.refuses_login:
            return 2, "", "psql: error: fe_sendauth: no password supplied"
        if "SHOW server_version_num" in argv:
            version = self.version_num
            if self.later:
                self.version_num = self.later.pop(0)
            return 0, f"{version}\n", ""
        return 0, "$libdir\n", ""

    def subprocess_run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """For a ``patch`` of ``subprocess.run``: the caller's own query is captured with the probes."""
        return self.run(tuple(argv), {})

    def queries(self) -> list[tuple[str, ...]]:
        return [call for call in self.calls if "-h" in call]


def _fixed_tools(version_num: int) -> ToolHost:
    """One ``psql`` on PATH, for the tests whose subject is the caller's own query."""
    major = version_num // 10_000

    def run(argv: tuple[str, ...], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
        output = "" if argv[0].startswith("/usr/") or argv[0] == "/bin/ps" else f"psql (PostgreSQL) {major}.0" if argv[-1] == "--version" else str(version_num)
        return subprocess.CompletedProcess(argv, 0, output, "")

    return ToolHost(which=lambda name: "psql", executable=lambda path: str(path) == "psql", run=run)


def _record() -> InstanceRecord:
    record = Mock(spec=InstanceRecord, target="/nonexistent/census-target")
    record.name = "census"
    return record


def _reader(code: int, stdout: str, stderr: str = "") -> Callable[[], tuple[int, str, str]]:
    def _read() -> tuple[int, str, str]:
        return code, stdout, stderr

    return _read


def _advisory(code: int, stdout: str, stderr: str = "") -> dict[str, JsonValue]:
    reader = _reader(code, stdout, stderr)
    results = collect_postgres_pin_advisories(_record(), version_reader=reader)
    _check(len(results) == 1, f"the census stopped emitting exactly one check: {len(results)}")
    entry = results[0]
    assert isinstance(entry, dict)
    _check(str(entry["check_id"]) == _PIN_ID, f"unexpected check id: {entry['check_id']}")
    return entry


def _assert_pinned_major_is_green() -> None:
    advisory = _advisory(0, f"{_REQUIRED_POSTGRES_MAJOR}0004\n")
    _check(
        advisory["status"] == "verified",
        f"the pinned major was not verified: {advisory['status']}",
    )
    _check(
        advisory["blocking"] is False,
        "a postgres pin advisory must never block a doctor result",
    )
    observed = advisory["observed"]
    assert isinstance(observed, dict)
    _check(
        observed["postgres_major"] == _REQUIRED_POSTGRES_MAJOR,
        f"the observed major was not recorded: {observed['postgres_major']}",
    )


def _assert_newer_majors_are_green() -> None:
    for major in (18, 19, 20):
        advisory = _advisory(0, str(major * 10000))
        _check(advisory["status"] == "verified", f"PostgreSQL {major} should pass")


def _assert_older_major_is_also_named() -> None:
    """The divergence is two-sided: an older major is as unpinned as a newer one."""

    advisory = _advisory(0, f"{_REQUIRED_POSTGRES_MAJOR - 1}0009\n")
    _check(
        advisory["reason_code"] == "postgres_major_unpinned",
        f"an older major was not named: {advisory['reason_code']}",
    )


def _assert_unreadable_server_is_unknown_not_green() -> None:
    """An unreadable server probe is not a passing probe."""

    advisory = _advisory(2, "", "psql: connection to server failed")
    _check(
        advisory["status"] == "unknown",
        f"an unreadable server did not read as unknown: {advisory['status']}",
    )
    _check(
        advisory["reason_code"] == "postgres_version_unreadable",
        f"an unreadable server was not named: {advisory['reason_code']}",
    )


def _assert_unparseable_version_is_its_own_name() -> None:
    advisory = _advisory(0, "unknown-build\n")
    _check(
        advisory["status"] == "unknown",
        f"an unparseable version did not read as unknown: {advisory['status']}",
    )
    _check(
        advisory["reason_code"] == "postgres_version_unparseable",
        f"an unparseable version was not named: {advisory['reason_code']}",
    )


def _assert_default_reader_queries_the_running_server() -> None:
    """The default reader must not mistake a client binary for the server."""

    commands: list[list[str]] = []

    def _run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, f"{_REQUIRED_POSTGRES_MAJOR}0004\n", "")

    with (
        patch.object(census, "_TOOLS", _fixed_tools(_REQUIRED_POSTGRES_MAJOR * 10_000 + 4)),
        patch("solet_manager.doctor_postgres_pin_census.subprocess.run", _run),
    ):
        entries = collect_postgres_pin_advisories(_record())

    _check(len(entries) == 1, f"the default reader emitted {len(entries)} checks")
    entry = entries[0]
    assert isinstance(entry, dict)
    _check(entry["status"] == "verified", "the queried pinned server was not verified")
    argv = commands[0]
    _check(
        "--dbname" in argv and argv[argv.index("--dbname") + 1] == "postgres",
        f"the probe did not name the postgres database, so psql would connect to an implicit OS-user one: {argv}",
    )
    _check(
        commands
        == [
            [
                "psql",
                "--no-psqlrc",
                "-h",
                "localhost",
                "-p",
                "5432",
                "--tuples-only",
                "--no-align",
                "--dbname",
                "postgres",
                "--command",
                "SHOW server_version_num",
                "-w",
            ]
        ],
        f"doctor did not issue the runtime server-version query: {commands}",
    )
    _check(
        entry["source"] == shlex.join(argv),
        f"the advisory source did not match the psql argv: {entry['source']!r} != {shlex.join(argv)!r}",
    )


def _assert_required_major_matches_bootstrap() -> None:
    """The census's pin and the installer's pin must be the same integer.

    Two independently-declared copies of one constant is exactly the shape that
    drifts silently, so the drift is a red here rather than a disagreement
    discovered on a target.
    """

    bootstrap = Path(__file__).resolve().parents[2] / "bootstrap.py"
    _check(bootstrap.is_file(), f"bootstrap.py not found at {bootstrap}")
    text = bootstrap.read_text(encoding="utf-8")
    match = re.search(r"^_SUPPORTED_POSTGRES_MAJOR\s*=\s*(\d+)", text, re.MULTILINE)
    _check(match is not None, "bootstrap.py no longer declares _SUPPORTED_POSTGRES_MAJOR")
    assert match is not None
    _check(
        int(match.group(1)) == _REQUIRED_POSTGRES_MAJOR,
        f"pin drift: bootstrap says {match.group(1)}, census says {_REQUIRED_POSTGRES_MAJOR}",
    )


def check_lost_vector() -> None:
    query = subprocess.CompletedProcess([], 0, "$libdir:/missing/opt/pgvector/lib/postgresql@18", "")
    with (
        patch.object(census, "_TOOLS", _fixed_tools(180000)),
        patch("solet_manager.doctor_postgres_pin_census.subprocess.run", return_value=query) as probe,
        patch("solet_manager.doctor_postgres_pin_census.shutil.which", return_value=None),
    ):
        assert "brew install pgvector" in str(missing_vector_repair("orchid"))
        assert "orchid" in probe.call_args.args[0]


def check_profile() -> None:
    with TemporaryDirectory() as root, patch.object(census, "_TOOLS", _fixed_tools(170000)), patch("solet_manager.doctor_postgres_pin_census.subprocess.run") as run:
        config = Path(root) / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        run.return_value = subprocess.CompletedProcess([], 0, "$libdir", "")
        for settings in ({"database": "renamed", "user": "census"}, {"user": "other"}, {"port": "5544", "host": "db"}):
            config.write_text(json.dumps(settings))
            assert missing_vector_repair("census", Path(root)) is None
            args = run.call_args.args[0]
            for flag, value in (("-h", settings.get("host", "localhost")), ("-p", settings.get("port", "5432")), ("-d", settings.get("database", "census"))):
                assert args[args.index(flag) + 1] == value, args
            assert "-U" not in args, args
        record = Mock(spec=InstanceRecord, target=root)
        record.name = "census"
        run.return_value = subprocess.CompletedProcess([], 0, "170000", "")
        collect_postgres_pin_advisories(record)
        assert run.call_args.args[0][3:6] == ["db", "-p", "5544"]
        assert "-U" not in run.call_args.args[0] and run.call_args.args[0][-1] == "-w"
        config.write_text("{invalid")
        run.reset_mock()
        collect_postgres_pin_advisories(record)
        assert "Cannot read" in str(missing_vector_repair("census", Path(root)))
        run.assert_not_called()


def check_corrupt_server_record_is_unknown() -> None:
    """A record that cannot be read leaves the advisory unknown; it does not raise."""
    with TemporaryDirectory() as root, patch.object(Path, "home", return_value=Path(root)), patch("solet_manager.doctor_postgres_pin_census.subprocess.run") as run:
        config = Path(root) / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"user": "census"}))
        stored = Path(root) / ".ananta" / "runtime" / "census.postgres_server.json"
        stored.parent.mkdir(parents=True)
        stored.write_text("{invalid")
        record = Mock(spec=InstanceRecord, target=root)
        record.name = "census"
        entry = collect_postgres_pin_advisories(record)[0]
        assert isinstance(entry, dict) and entry["status"] == "unknown", entry
        run.assert_not_called()


def check_named_login_needs_a_password() -> None:
    """Setup trusts the administrator only, so a look that names a login gets no answer."""

    def run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "-U" in argv:
            return subprocess.CompletedProcess(argv, 2, "", "fe_sendauth: no password supplied")
        output = "180000" if argv[-1] != "SHOW dynamic_library_path" and "SHOW server_version_num" in argv else "$libdir:/missing/opt/pgvector/lib/postgresql@18"
        return subprocess.CompletedProcess(argv, 0, output, "")

    with (
        TemporaryDirectory() as root,
        patch.object(census, "_TOOLS", _fixed_tools(180000)),
        patch("solet_manager.doctor_postgres_pin_census.subprocess.run", run),
        patch("solet_manager.doctor_postgres_pin_census.shutil.which", side_effect=lambda name: None if name == "brew" else name),
    ):
        config = Path(root) / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        for settings in ({"user": "census"}, {"database": "renamed", "user": "census"}, {"user": "other"}):
            config.write_text(json.dumps(settings))
            assert "brew install pgvector" in str(missing_vector_repair("census", Path(root))), settings
            record = Mock(spec=InstanceRecord, target=root)
            record.name = "census"
            entry = collect_postgres_pin_advisories(record)[0]
            assert isinstance(entry, dict) and "brew install pgvector" in str(entry), entry


def check_saved_login_stays_with_its_server() -> None:
    from solet_manager.doctor_postgres_pin_census import PostgresTarget, _saved_login

    with patch("solet_manager.doctor_postgres_pin_census.postgres_admin_env", return_value={"PGPORT": "5432"}):
        _check(_saved_login("orchid", PostgresTarget("localhost", 5432, "renamed", "orchid")) is not None, "the saved login reaches its own server")
        for host, port in (("db.example", 5432), ("localhost", 6000)):
            _check(_saved_login("orchid", PostgresTarget(host, port, "orchid", "orchid")) is None, "the saved login stays with its own server")


def _doctor_on(mac: FakeMac, port: int = 5432) -> dict[str, JsonValue]:
    with TemporaryDirectory() as root, patch.object(census, "_TOOLS", mac.tools()), patch("solet_manager.doctor_postgres_pin_census.subprocess.run", mac.subprocess_run):
        config = Path(root) / "profile" / "config" / "plugins" / "postgres_state_management_plugin.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"port": port}))
        record = Mock(spec=InstanceRecord, target=root)
        record.name = "census"
        entry = collect_postgres_pin_advisories(record)[0]
    assert isinstance(entry, dict)
    return entry


def check_doctor_uses_the_serving_tools() -> None:
    """A stale PATH and an idle Brew 17 beside the server that runs: both reads go through the server's own ``psql``."""
    for place, major, hidden in (("app", 19, False), ("edb", 18, True), ("brew", 18, False)):
        with TemporaryDirectory() as root:
            mac = FakeMac(Path(root), major * 10_000 + 1)
            if place != "brew":
                mac.path_psql = mac.install("stale", 16)
                mac.install("brew", 17)
            client = mac.install(place, major)
            mac.listener, mac.listener_hidden = client.parent / "postgres", hidden
            entry = _doctor_on(mac, 5544)
            _check(entry["status"] == "verified", f"{place}: {entry}")
            reads = [call for call in mac.queries() if "--command" in call or "-d" in call and "SHOW dynamic_library_path" in call]
            _check(len(reads) == 2 and all(call[0] == str(client) for call in reads), f"{place}: both reads use {client}: {reads}")
            _check(all(call[call.index("-p") + 1] == "5544" for call in mac.queries()), f"{place}: no switch to another port")
            _check(str(client) in shlex.split(str(entry["source"])), f"{place}: the source names the client: {entry['source']}")


def check_listener_sibling_wins_within_a_major() -> None:
    with TemporaryDirectory() as root:
        mac = FakeMac(Path(root), 180002)
        mac.install("brew", 18)
        serving = mac.install("edb", 18)
        mac.listener, mac.listener_hidden = serving.parent / "postgres", True
        _check(find_serving_psql("localhost", 5432, tools=mac.tools()).client == serving, "the listening server's own psql")


def check_cross_prefix_matching() -> None:
    with TemporaryDirectory() as root:
        mac = FakeMac(Path(root), 180002)
        mac.install("brew", 19)
        client = mac.install("intel", 18)
        found = find_serving_psql("localhost", 5432, tools=mac.tools())
        _check((found.client, found.major, found.problem) == (client, 18, None), f"the serving major from the other prefix: {found}")


def check_doctor_says_why_it_cannot() -> None:
    with TemporaryDirectory() as root, patch.dict(os.environ, {"PGPASSWORD": "s3cret-word", "PGHOSTADDR": "10.0.0.1"}):
        mac = FakeMac(Path(root))
        _expect_unknown(mac, "No PostgreSQL client tools were found")
        mac.install("brew", 17)
        _expect_unknown(mac, "is PostgreSQL 19, and no client tools of that major")
        mac.refuses_login = True
        _expect_unknown(mac, "refused the login")
        mac.refuses_login = False
        mac.install("app", 19)
        mac.path_psql = mac.install("stale", 16)
        mac.later = [180000]
        _expect_unknown(mac, "changed while it was being looked at")


def _expect_unknown(mac: FakeMac, reason: str) -> None:
    entry = _doctor_on(mac)
    _check(entry["status"] == "unknown" and reason in str(entry), f"expected {reason!r}: {entry}")
    _check("s3cret-word" not in str(entry), "no secret in the output")


def main() -> int:
    check_corrupt_server_record_is_unknown()
    check_doctor_uses_the_serving_tools()
    check_listener_sibling_wins_within_a_major()
    check_cross_prefix_matching()
    check_doctor_says_why_it_cannot()
    check_named_login_needs_a_password()
    check_profile()
    check_saved_login_stays_with_its_server()
    from solet_manager.abandon_host import Unreadable
    from solet_manager.doctor_postgres_pin_census import PostgresTarget, _run_psql_server_version

    with patch("solet_manager.doctor_postgres_pin_census.postgres_admin_env", side_effect=Unreadable("lost", repair="Run setup again")):
        assert missing_vector_repair("orchid") is None
        assert _run_psql_server_version(name="orchid", target=PostgresTarget("localhost", 5432, "orchid", "orchid"))[0] != 0
    check_lost_vector()
    _assert_pinned_major_is_green()
    _assert_newer_majors_are_green()
    _assert_older_major_is_also_named()
    _assert_unreadable_server_is_unknown_not_green()
    _assert_unparseable_version_is_its_own_name()
    _assert_default_reader_queries_the_running_server()
    _assert_required_major_matches_bootstrap()
    print(f"doctor_postgres_pin_census_smoke OK: {_checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
