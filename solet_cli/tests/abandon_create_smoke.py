#!/usr/bin/env python3
"""``solet abandon`` through ``cli.run``: real files in a made-up home, a double for launchd, PostgreSQL and Keychain."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import cast
from unittest.mock import patch

from _abandon_interrupted_cases import beside_reconciliations, create_after_abandon, drift_stops, gone_and_rewritten, interrupted, replay_edges, shared_list
from _abandon_support import REPO, Host, Lab, World, check, checks, refused, state
from doctor_postgres_pin_census_smoke import FakeMac
from solet_manager import abandon, abandon_host, abandon_work, host_option_binding
from solet_manager.registry import InstanceRegistry


def _full_installation_goes(lab: Lab) -> None:
    """(a), (e) both present, (2)."""
    world = lab.world()
    world.full("alpha")
    world.host.keychain[("alpha.postgres_server_login", "password")] = "20270101000000Z"
    record = world.home / ".ananta" / "runtime" / "alpha.postgres_server.json"
    record.write_text(json.dumps({"host": "localhost", "port": 5432, "kind": "existing", "admin": "postgres"}))
    with patch("solet_manager.abandon_host._keychain_env", side_effect=abandon_host.Unreadable("lost", repair="Run setup again")):
        check("alpha.postgres_server.json" in json.dumps(world.preview("alpha").data), "lost login still lists the record")
    record.unlink()
    before = state(world)
    preview = world.preview("alpha")
    check(state(world) == before, "a dry run changes no byte and no host state")
    listed = json.dumps(preview.data)
    for item in ("local.solet.alpha.router", "alpha-vault / master-key", "alpha.postgres_server_login / password", "alpha.postgres_state_management_plugin / db_password", ".local/bin/alpha", ".zshrc", "Solets/alpha", "runtime/alpha.draining", "releases/alpha", "in the list of solets"):
        check(item in listed, f"the list names {item}")
    commands = cast(list[str], preview.data["postgresql_manual_commands"])
    check([Path(shlex.split(command)[0]).name for command in commands] == ["dropdb", "dropuser"] and all(command.endswith("-- alpha") for command in commands), "manual commands, database first")
    check("loses the encrypted sign-ins" in preview.message and "read the old contents" in preview.message, "the losses are said before consent")
    fingerprint = str(preview.data["approval_fingerprint"])
    check(world.yes("alpha", fingerprint).status == "abandoned", "it is done")
    _effects_as_listed(world)
    _what_was_kept(world)
    _name_is_free(world, fingerprint)


def _effects_as_listed(world: World) -> None:
    _shared_things_untouched(world)
    order = [call[1] if call[0] == "launchctl" else call[0] for call in world.host.mutations()]
    check(order == ["bootout", "bootout", "delete", "delete", "delete", "delete"], f"jobs before keys: {order}")
    check(not world.host.keychain and not world.host.jobs, "keys and jobs are gone")


def _shared_things_untouched(world: World) -> None:
    check(world.host.roles == {"alpha"} and world.host.databases == {"alpha"}, "PostgreSQL stays")
    check(all("DROP" not in call[-1].upper() for call in world.host.calls if call[0] == "psql"), "PostgreSQL is only read")
    named = " ".join(" ".join(call) for call in world.host.calls if call[0] != "psql")
    check("brew" not in named and "postgresql@" not in named and "lmstudio" not in named, "no shared service is named")


def _what_was_kept(world: World) -> None:
    aside = next((world.home / "Solets").glob("alpha.abandoned-*"))
    check((aside / "client" / "bin" / "x").is_file() and (aside / "host-state" / "runtime" / "alpha.draining").is_file() and (aside / "host-state" / "releases" / "alpha").is_dir(), "kept aside in the renamed folder")
    zshrc = (world.home / ".zshrc").read_text(encoding="utf-8")
    check(zshrc == "# mine\n# after\n", "only the block is cut")
    check("BEGIN SOLET alpha" in next(world.home.glob(".zshrc.abandoned-alpha-*")).read_text(encoding="utf-8"), "the copy keeps it")


def _name_is_free(world: World, fingerprint: str) -> None:
    check(not world.listed("alpha") and not world.paths.transaction_path("alpha").exists(), "the name is free")
    check("alpha" not in json.dumps(world.run("list").data), "solet list does not name it")
    check(world.yes("alpha", fingerprint).status == "abandoned", "a second approval gets the receipt")
    check(world.create_preview("alpha", "").status == "preview_ready", "create with another choice is not refused")
    world.journal("alpha")
    again = world.yes("alpha", fingerprint)
    check(again.error_kind == "probe_drift" and world.listed("alpha"), "an old approval does nothing to a new installation")


def _early_stops(lab: Lab) -> None:
    """(b) and (e) singletons."""
    for database, role, label in ((False, False, "before the folder"), (False, True, "role only"), (True, False, "database only")):
        world = lab.world()
        world.journal("alpha")
        if role:
            world.host.roles.add("alpha")
        if database:
            world.host.databases.add("alpha")
        preview = world.preview("alpha")
        check(cast(list[str], preview.data["removed"]) == ["the row 'alpha' in the list of solets"], f"{label}: only what is there")
        programs = [Path(shlex.split(command)[0]).name for command in cast(list[str], preview.data["postgresql_manual_commands"])]
        check(programs == (["dropuser"] if role else []) + (["dropdb"] if database else []), f"{label}: commands for existing objects only")
        check(world.abandon("alpha").status == "abandoned" and not world.listed("alpha"), f"{label}: works")
    world = lab.world()
    world.full("alpha")
    shutil.rmtree(world.target("alpha"))
    check(world.abandon("alpha").status == "abandoned", "a folder deleted by hand")
    aside = next((world.home / "Solets").glob("alpha.abandoned-*"))
    check((aside / "host-state" / "runtime" / "alpha.bridge.port").is_file() and not world.host.keychain, "the folder is made for the runtime files")


def _refusals(lab: Lab) -> None:
    """(c)."""
    world = lab.world()
    world.full("alpha")
    world.host.keychain[("alpha.postgres_server_login", "password")] = "20270101000000Z"
    before = state(world)
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
    check(world.yes("alpha", "sha256:" + "0" * 64).error_kind == "probe_drift", "a wrong fingerprint")
    try:
        world.run("abandon", "alpha", "--yes")
    except Exception as error:  # noqa: BLE001 - the carrier error's class is cli's
        check("--approval-fingerprint" in str(error), "a missing fingerprint")
    else:
        check(False, "a missing fingerprint")
    check(world.run("abandon", "alpha").error_kind == "approval_required", "no approval")
    refused(lambda: world.preview("nobody"), "there is no unfinished installation", "an unknown name")
    check(state(world) == before, "nothing changed")
    world.host.keychain[("alpha-vault", "master-key")] = "20270101000000Z"
    check(world.yes("alpha", fingerprint).error_kind == "probe_drift" and world.listed("alpha"), "an outdated fingerprint")
    record = InstanceRegistry(world.paths.registry_path).get("alpha")
    assert record is not None
    InstanceRegistry(world.paths.registry_path).add(replace(record, lifecycle_state="verified"))
    refused(lambda: world.preview("alpha"), "is finished", "a finished solet")
    original = abandon.read_maintenance_inventory_v2
    abandon.read_maintenance_inventory_v2 = lambda _path: cast("tuple[object, ...]", (type("Row", (), {"name": "alpha"})(),))
    try:
        refused(lambda: world.preview("alpha"), "maintenance list", "a solet in the maintenance list")
    finally:
        abandon.read_maintenance_inventory_v2 = original


def _foreign_things_stay(lab: Lab) -> None:
    """(f), (j), (l)."""
    world = lab.world()
    world.journal("alpha")
    world.folder("alpha")
    shutil.rmtree(world.target("alpha") / ".git")
    plist = world.home / "Library" / "LaunchAgents" / "local.solet.alpha.plist"
    plist.write_bytes(b'<?xml version="1.0"?><plist version="1.0"><dict><key>ProgramArguments</key><array><string>/elsewhere/python3</string></array></dict></plist>')
    (world.home / ".local" / "bin" / "alpha").symlink_to("/elsewhere/alpha")
    world.host.databases.add("alpha")
    for name in ("alpha2",):
        world.full(name)
    runtime = world.home / ".ananta" / "runtime"
    (runtime / "alpha-test").mkdir()
    for name in ("alpha-blue.draining", "alpha-green.bridge.port", "alpha-test.port"):
        (runtime / name).write_text(name, encoding="utf-8")
    others = {path: value for path, value in world.snapshot().items() if "alpha2" in path or "alpha-" in path}
    jobs, keys = dict(world.host.jobs), dict(world.host.keychain)
    preview = world.preview("alpha")
    stays = " ".join(cast(list[str], preview.data["stays"]))
    for item in ("Solets/alpha:", "local.solet.alpha.plist", ".local/bin/alpha:", 'database "alpha"', "alpha-blue.draining", "alpha-green.bridge.port"):
        check(item in stays, f"stays names {item}: {stays}")
    check(world.abandon("alpha").status == "abandoned", "done")
    check(plist.is_file() and world.target("alpha").is_dir() and (world.home / ".local" / "bin" / "alpha").is_symlink(), "foreign things are still there")
    _the_other_solet_is_as_before(world, others, jobs, keys)


def _the_other_solet_is_as_before(world: World, others: dict[str, str], jobs: dict[str, tuple[int | None, str]], keys: dict[tuple[str, str], str]) -> None:
    after = world.snapshot()
    check(all(after.get(path) == value for path, value in others.items() if not path.startswith("manager/")), "the other solet's files are as before")
    check(world.host.jobs == jobs and world.host.keychain == keys and world.listed("alpha2"), "the other solet's jobs, keys and row are as before")
    check(all("alpha2" not in " ".join(call) for call in world.host.calls), "no call names the other solet")


def _colour_names(lab: Lab) -> None:
    """A name that reads as a colour of another keeps its ambiguous dotted files, both colours."""
    for colour in ("blue", "green"):
        world = lab.world()
        name = f"alpha-{colour}"
        world.journal(name)
        runtime = world.home / ".ananta" / "runtime"
        (runtime / f"{name}.draining").write_text("parent mark", encoding="utf-8")
        preview = world.preview(name)
        check(any(f"{name}.draining" in item and "'alpha'" in item for item in cast(list[str], preview.data["stays"])), f"{name}: listed under stays")
        check(f"{name}.draining" in json.dumps(world.abandon(name).data["stays"]), f"{name}: also in the result")
        check((runtime / f"{name}.draining").read_text(encoding="utf-8") == "parent mark", f"{name}: the mark is intact")
        check(world.create_preview(name, "").status == "preview_ready", f"{name}: the name is free; the stale mark is not the name")


def _running_and_unreadable(lab: Lab) -> None:
    """(g), (h), (i)."""
    world = lab.world()
    world.full("alpha")
    target = world.target("alpha")
    command = f"/x/python3 -m ananta.cli --app-home {target}/profile"
    router = world.host.jobs["local.solet.alpha.router"]

    def live_job() -> None:
        world.host.jobs["local.solet.alpha"] = (41, f"{target}/.venv/bin/python3")

    cases: tuple[tuple[str, Callable[[], None], str], ...] = (
        ("a live launchd process", live_job, "launchctl bootout gui/501/local.solet.alpha"),
        ("a process outside launchd", lambda: world.host.processes.append((42, command)), "kill 42"),
        ("only the health answer", lambda: setattr(world.host, "health_code", 0), "launchctl bootout gui/501/local.solet.alpha"),
    )
    idle = world.host.jobs["local.solet.alpha"]
    for label, start, repair in cases:
        world.host.jobs["local.solet.alpha.router"] = (7, router[1])
        start()
        before = state(world)
        refused(lambda: world.preview("alpha"), repair, label)
        refused(lambda: world.yes("alpha", "sha256:" + "0" * 64), "'alpha' is running", label)
        check(state(world) == before, f"{label}: nothing changed")
        world.host.jobs["local.solet.alpha"], world.host.processes, world.host.health_code = idle, [], None
    fingerprint = str(world.preview("alpha").data["approval_fingerprint"])
    seen: list[int] = []

    def starts_later() -> None:
        seen.append(1)
        if len(seen) == 7:
            world.host.processes.append((43, command))

    world.host.on_call = starts_later
    before = state(world)
    refused(lambda: world.yes("alpha", fingerprint), "running", "one that starts between the approval and the work")
    check(state(world) == before, "nothing changed")
    world.host.on_call, world.host.processes = None, []
    check(world.abandon("alpha").status == "abandoned", "(h) after the stop it ends as in (a); a router alone is not running")
    for unreadable in ("launchd", "ps", "health"):
        world = lab.world()
        world.full("alpha")
        world.host.unreadable = unreadable
        before = state(world)
        word = {"launchd": "launchd could not be read", "ps": "process table", "health": "health question"}[unreadable]
        refused(partial(world.preview, "alpha"), word, f"(i) {unreadable}")
        check(state(world) == before, f"(i) {unreadable}: nothing changed")


def _unverified_is_not_absent(lab: Lab) -> None:
    """No ``psql``: the role and the database are listed as unverified and kept, with the way to look and remove."""
    world = lab.world()
    world.full("alpha")
    seams = world.host.seams
    abandon_host.real_host = lambda: replace(seams(), find_psql=lambda: None)
    preview = world.preview("alpha")
    listed = json.dumps(preview.data)
    for word in ("role", "database"):
        check(f'PostgreSQL {word} \\"alpha\\" on localhost:5432' in listed and "not verified, so it is kept" in listed, f"the {word} is listed as unverified")
    check(preview.data["postgresql_manual_commands"] == [] and "dropdb" in preview.message and "No PostgreSQL client tools were found" in listed, "guidance, and no command")
    abandon_host.real_host = seams
    world.host.roles.clear()
    world.host.databases.clear()
    check("PostgreSQL role" not in json.dumps(world.preview("alpha").data), "confirmed absence is not listed")


def _serving_tools_are_named(lab: Lab) -> None:
    """A stale PATH and an idle Brew 17: the read and the commands use the tools beside the running server."""
    for place, major, hidden in (("app", 19, False), ("edb", 18, True), ("brew", 18, False)):
        world = lab.world()
        world.full("alpha")
        mac = FakeMac(world.home.parent, major * 10_000 + 1)
        if place != "brew":
            mac.path_psql = mac.install("stale", 16)
            mac.install("brew", 17)
        client = mac.install(place, major)
        mac.listener, mac.listener_hidden = client.parent / "postgres", hidden
        host = replace(world.host.seams(), find_psql=None, tools=mac.tools())
        abandon_host.real_host = lambda host=host: host
        commands = cast(list[str], world.preview("alpha").data["postgresql_manual_commands"])
        check([shlex.split(command)[:5] for command in commands] == [[str(client.parent / program), "-h", "localhost", "-p", "5432"] for program in ("dropdb", "dropuser")], f"{place}: {commands}")
        reads = [call for call in world.host.calls if call[0] == "psql"]
        check(bool(reads) and all(call[1] == str(client) for call in reads), f"{place}: the read uses the serving psql")
        check(all(command.endswith("-- alpha") for command in commands), f"{place}: only this solet's objects are named")
    _logins(lab)


def _logins(lab: Lab) -> None:
    world = lab.world()
    world.full("alpha")
    mac = FakeMac(world.home.parent, 190001)
    client = mac.install("app", 19)
    host = replace(world.host.seams(), find_psql=None, tools=mac.tools())
    environments: list[dict[str, str]] = []

    def answered(argv: tuple[str, ...], env: dict[str, str] | None = None) -> object:
        environments.append(env or {})
        return mac.run(argv, {}) if argv[-1] != "--version" and "rolname" not in argv[-1] else host.psql(argv)

    saved = {"PGUSER": "admin", "PGPASSWORD": "s3cret-word", "PGHOST": "localhost", "PGPORT": "5432"}
    record = world.home / ".ananta" / "runtime" / "alpha.postgres_server.json"
    record.write_text(json.dumps({"host": "localhost", "port": 5432, "kind": "existing", "admin": "admin"}))
    with patch.object(abandon_host, "_keychain_env", return_value=saved), patch.object(abandon_host, "_run", answered):
        facts = abandon_host.postgres_presence(host, "alpha")
    check((facts["admin"], facts["role"], facts["client"]) == ("admin", True, str(client)) and environments == [saved], f"the saved login reads with the serving psql: {facts}")
    check("s3cret-word" not in json.dumps(facts), "no secret in what is listed")
    record.unlink()
    mac.refuses_login = True
    abandon_host.real_host = lambda: host
    preview = world.preview("alpha")
    listed = json.dumps(preview.data)
    check("refused the login" in listed and "not verified, so it is kept" in listed and preview.data["postgresql_manual_commands"] == [], f"a denied login leaves both unverified: {listed}")


def _texts() -> None:
    """(3): the refusals of a changed choice or input name the way out."""
    sources = REPO / "solet_cli" / "src" / "solet_manager"
    for name in ("plan_builder.py", "resume_rules.py", "transaction.py"):
        check("`solet abandon " in (sources / name).read_text(encoding="utf-8"), f"{name} names solet abandon")


def main() -> int:
    real_host, real_checkpoint, home = abandon_host.real_host, abandon_work.checkpoint, os.environ.get("HOME", "")
    real_platform = host_option_binding.read_host_platform
    try:
        with tempfile.TemporaryDirectory() as raw:
            lab = Lab(Path(raw).resolve())
            client = FakeMac(Path(raw).resolve()).install("app", 19)
            original = Host.seams
            Host.seams = lambda host: replace(original(host), find_psql=lambda: str(client))
            for case in (_unverified_is_not_absent, _serving_tools_are_named, _full_installation_goes, _early_stops, _refusals, _foreign_things_stay, _colour_names, _running_and_unreadable, interrupted, drift_stops, gone_and_rewritten, replay_edges, shared_list, beside_reconciliations, create_after_abandon):
                case(lab)
        _texts()
    finally:
        abandon_host.real_host, abandon_work.checkpoint, os.environ["HOME"] = real_host, real_checkpoint, home
        host_option_binding.read_host_platform = real_platform
    print(f"abandon_create_smoke: {checks[0]} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
