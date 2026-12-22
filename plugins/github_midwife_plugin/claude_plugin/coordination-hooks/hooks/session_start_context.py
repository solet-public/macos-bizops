#!/usr/bin/env python3
"""Bounded, read-only peer-inbox and ruling-article observation for SessionStart.

Python 3.13. No session claims, display acknowledgements, files or register
writes. Ruling articles are read from the solet's local collection. Without a collection, the seed statement is read
from its local file or through the bridge; the inbox is read through the bridge. An env-less session (no launcher identity; desktop app or
hand-started) reads its fleet identity through the read-only
_session_identity.py, and this hook then prints one line naming that identity
and the CLI claim path. Failures are context, never an empty-state assertion
or startup veto. It answers startup, resume, clear and compact.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

_HOOK_DIRECTORY = str(Path(__file__).resolve().parent)
if _HOOK_DIRECTORY not in sys.path:
    sys.path.insert(0, _HOOK_DIRECTORY)
import _session_identity as session_identity  # noqa: E402 -- sibling helper beside this hook

# The inbox read and the bridge read of the principles (used only when no statement file is found) are each capped here.
# The principles are read first, from the solet's own file when there is one, which no host load slows, so with a file the
# worst case is this one cap, 3.5 s, and with no file 2 x READ_SECONDS = 7.0 s, both under the 30 s hooks.json timeout. A bridge
# read measured 1.8 to 3.0 s at host load 5 and 7.5 to 61.6 s at load above 30, so no cap on it is both short and safe; a
# timeout drops the principles from the session start, which is why the file comes first.
READ_SECONDS = 3.5
INBOX_BYTES = 1000
# The host measures the complete additionalContext string in UTF-16 code units.
HOST_CONTEXT_UNITS = 10_000
_HOST_OVERFLOW = "SessionStart host limit exceeded; some context was omitted.\n"
# After a compaction the host runs SessionStart again with source "compact"; the hook answers it as it answers a start, so the
# principle statement is in the session's context again. Any other source gets no output.
ACTIVATION_SOURCES = frozenset({"startup", "resume", "clear", "compact"})
HORIZON = "1970-01-01T00:00:00Z"
INBOX_PROCESS = "plugin::agent_messaging_plugin::peer_inbox"
PRINCIPLE_PROCESS = "service_interface::knowledge_service::read_file"
PRINCIPLE_ARGUMENTS = {
    "name": "ananta_platform",
    "path": "24_operator_communication/principles_statement.md",
}
STATEMENT_FILE = Path("ananta/knowledge_bases", PRINCIPLE_ARGUMENTS["name"], PRINCIPLE_ARGUMENTS["path"])  # where a solet keeps the article, under its root
PRINCIPLE_HEADING = "## Approved statement"
PRINCIPLE_LABEL = "Principles (this solet's knowledge base, ananta_platform/24_operator_communication/principles_statement.md):"
PRINCIPLE_CLIPPED = "Principles clipped to fit the SessionStart host limit."
_MARKDOWN_HEADING = re.compile(r"#{1,6}\s")

RULING_DIRECTORY = STATEMENT_FILE.parent.parent / "principles"
RULING_BEGIN = "BEGIN RULING"
RULING_END = "END RULING"
RULING_UNAVAILABLE = "Ruling articles unavailable"
_CANONICAL_RULING_ID = re.compile(r"rul_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_NO_RULING_COLLECTION = f"{RULING_UNAVAILABLE} (no collection directory)."
_RULING_MARKER = re.compile(r"^(BEGIN RULING|END RULING)\r?$", re.MULTILINE)
_RULING_METADATA = (
    r"ADDED|COMPANIONS?|CONTEXT|COVERAGE|DEFINITION|DRAFT PURPOSE|DRAFT WORDING|EARLIER(?: USER WORDS)?|"
    r"INSTANCE|ITS PARTS|RENAMED|SOURCE|SPLIT|STATEMENT|STORY|THE SAME USER, MINUTES EARLIER|"
    r"USER'S WORDS|USER WORDS THAT LED TO IT"
)
# The marked body is verbatim. Historical attribution headings include qualified period and comma forms.
_RULING_FIELD = re.compile(
    r"^(?:(PRINCIPLE(?=(?: \(USER\b.*\))?:)|PURPOSE(?=:))"
    rf"|(?:{_RULING_METADATA})(?::| \(.*\)(?::|\.(?=[ \t]|$)))"
    r"|(?:ITS PARTS|SOURCE) \(.*\), [^:]+:|THE SAME USER, MINUTES EARLIER, [^:]+:"
    rf"|#{{1,6}}[ \t]+(?:{_RULING_METADATA}):?(?:[ \t]+#+)?[ \t]*$)"
)
_PRINCIPLE_FIELD = re.compile(r"^PRINCIPLE(?: \(USER\b.*\))?:[ \t]*")


class ContextReadError(Exception):
    """A safe error class, never raw child stderr or database credentials."""


def _json_object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContextReadError("InvalidResponse")
    return value


def _json_list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise ContextReadError("InvalidResponse")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ContextReadError("InvalidResponse")
    return value


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _bounded(text: str, budget: int) -> str:
    if len(text.encode("utf-8")) > budget:
        raise ContextReadError("ByteBudgetExceeded")
    return text


def _run(argv: list[str], timeout: float) -> dict[str, Any]:
    if timeout <= 0:
        raise ContextReadError("TimeoutExpired")
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode:
        raise ContextReadError("source_unavailable" if result.returncode == 3 else "ProcessExit")
    return _json_object(json.loads(result.stdout))


def _approved_statement(article: str) -> str:
    """The text under the approved-statement heading, up to the next heading or the end of the article."""
    section: list[str] | None = None
    for line in article.splitlines():
        if section is None:
            if line.rstrip() == PRINCIPLE_HEADING:
                section = []
        elif _MARKDOWN_HEADING.match(line):
            break
        else:
            section.append(line)
    text = "\n".join(section or []).strip()
    if not text:
        raise ContextReadError("StatementMissing")
    return text


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _clip_statement(text: str, units: int) -> str:
    """Keep whole lines when possible, or a whole-code-point prefix of a long first line."""
    kept: list[str] = []
    for line in text.split("\n"):
        size = _utf16_units(line) + bool(kept)
        if size > units:
            break
        kept.append(line)
        units -= size
    if kept:
        return "\n".join(kept)
    return text.encode("utf-16-le")[: units * 2].decode("utf-16-le", errors="ignore")


def _bridge_root() -> Path | None:
    """The tree the bridge in use runs from: ``<root>/.venv/bin/solet-bridge`` in a checkout, ``<release>/venv/bin/solet-bridge`` in a deployed release."""
    bridge = os.environ.get("SOLET_BRIDGE", "solet-bridge")
    if os.sep in bridge:
        located: Path | None = Path(bridge)
    else:  # a bare name is the first PATH directory that holds a file of that name
        located = next(
            (Path(directory) / bridge for directory in os.environ.get("PATH", "").split(os.pathsep) if directory and (Path(directory) / bridge).is_file()),
            None,
        )
    if located is None:
        return None
    parents = located.resolve().parents
    return parents[2] if len(parents) > 2 else None


def _statement_roots() -> list[Path]:
    """Where the solet's own knowledge base may be, in order: the project directory the host names, the working directory, the tree the bridge runs from, and that tree's ``code`` directory (a release's layout)."""
    roots = [Path(os.environ["CLAUDE_PROJECT_DIR"])] if os.environ.get("CLAUDE_PROJECT_DIR") else []
    with contextlib.suppress(OSError):  # a deleted working directory is no root, and no reason to fail a start
        roots.append(Path.cwd())
    bridge_root = _bridge_root()
    if bridge_root is not None:
        roots += [bridge_root, bridge_root / "code"]
    return roots


def _statement_file() -> Path | None:
    """The first regular file at the article's place under a root, or None when no root holds one."""
    return next((path for root in _statement_roots() if (path := root / STATEMENT_FILE).is_file()), None)


def _bridge_article(timeout: float) -> str:
    """The article text, read from the solet's knowledge base through its bridge within ``timeout``."""
    bridge = os.environ.get("SOLET_BRIDGE", "solet-bridge")
    job = _run([bridge, "call", PRINCIPLE_PROCESS, _encode(PRINCIPLE_ARGUMENTS)], timeout)
    if job.get("status") != "completed":
        raise ContextReadError("BridgeReadFailed")
    result = _json_object(job.get("result"))
    if result.get("status") != "success":
        raise ContextReadError("BridgeReadFailed")
    return _text(result.get("content"))


def _ruling_paths() -> list[Path] | None:
    """Select one local collection before enumeration, retaining its read failure."""
    for root in _statement_roots():
        directory = root / RULING_DIRECTORY
        try:
            mode = directory.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISDIR(mode):
            return sorted(path for path in directory.iterdir() if path.match("rul_*.md"))
    return None


def _ruling_span(article: str) -> tuple[str, str]:
    markers = list(_RULING_MARKER.finditer(article))
    if [marker[1] for marker in markers] != [RULING_BEGIN, RULING_END]:
        raise ContextReadError("StaleRuling")
    begin, end = markers
    # Only the framing newlines are excluded. In particular, hash the original CRLF bytes if present.
    span = article[begin.end() + 1 : end.start()].removesuffix("\n").removesuffix("\r")
    record = article[: begin.start()] + article[end.end() :]
    return record, span


def _check_ruling_record(record: str, ruling_id: str, span: str) -> None:
    expected = {
        "Ruling": ruling_id,
        "Ruling SHA-256": hashlib.sha256(span.encode("utf-8")).hexdigest(),
    }
    for field, value in expected.items():
        values = re.findall(rf"^{re.escape(field)}:[ \t]*(.*)$", record, re.MULTILINE)
        if values and [item.rstrip() for item in values] != [value]:
            raise ContextReadError("StaleRuling")


def _ruling_fields(span: str) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in span.splitlines():
        boundary = _RULING_FIELD.match(line)
        if boundary:
            current = None
            field = boundary[1]
            if field in {"PRINCIPLE", "PURPOSE"}:
                heading = _PRINCIPLE_FIELD.match(line) if field == "PRINCIPLE" else re.match(r"^PURPOSE:[ \t]*", line)
                if heading is None or field in fields:
                    raise ContextReadError("StaleRuling")
                current = fields[field] = [line[heading.end() :]]
        elif current is not None:
            current.append(line)
    return fields


def _ruling_entry(path: Path, heading: str) -> str:
    if not re.fullmatch(r"rul_[a-zA-Z0-9_-]+", path.stem):
        raise ContextReadError("StaleRuling")
    record, span = _ruling_span(path.read_bytes().decode("utf-8"))
    _check_ruling_record(record, path.stem, span)
    fields = {field: "\n".join(lines).strip() for field, lines in _ruling_fields(span).items()}
    if not fields.get("PRINCIPLE") or not all(fields.values()):
        raise ContextReadError("StaleRuling")
    return "\n".join(
        [
            f"Ruling: {heading}",
            *(f"{field}: {fields[field]}" for field in ("PRINCIPLE", "PURPOSE") if field in fields),
        ]
    )


def _ruling_omission(omissions: dict[str, tuple[int, str]], reason: str, path: Path) -> None:
    example = re.sub(r"[^a-zA-Z0-9_-]", "?", path.stem[:44])
    count, first = omissions.get(reason, (0, example))
    omissions[reason] = (count + 1, first)


def _ruling_section(entries: list[str]) -> str:
    return f"{RULING_BEGIN}\n" + "\n\n".join(entries) + f"\n{RULING_END}"


def _fit_rulings(entries: list[str], advisory: str) -> str:
    full = _ruling_section(entries + ([advisory] if advisory else []))
    if _utf16_units(full) <= HOST_CONTEXT_UNITS:
        return full

    def summary(omitted: int) -> str:
        overflow = f"Ruling articles truncated: {omitted}"
        return f"{overflow}; {advisory}" if advisory else overflow

    kept: list[str] = []
    size = _utf16_units(_HOST_OVERFLOW + _ruling_section([]))
    for entry in entries:
        entry_size = _utf16_units(entry) + 2  # includes the separator before the summary
        remaining = len(entries) - len(kept) - 1
        if size + entry_size + _utf16_units(summary(remaining)) <= HOST_CONTEXT_UNITS:
            kept.append(entry)
            size += entry_size
    return _HOST_OVERFLOW + _ruling_section([*kept, summary(len(entries) - len(kept))])


def _ruling_heading(ruling_id: str, prefixes: Counter[str]) -> str:
    short = ruling_id[:12]
    return short if _CANONICAL_RULING_ID.fullmatch(ruling_id) and prefixes[short] == 1 else ruling_id


def _read_rulings(paths: list[Path]) -> str:
    prefixes = Counter(path.stem[:12] for path in paths)
    entries: list[str] = []
    omissions: dict[str, tuple[int, str]] = {}
    for path in paths:
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            entries.append(_ruling_entry(path, _ruling_heading(path.stem, prefixes)))
        except (OSError, UnicodeError):
            _ruling_omission(omissions, "Ruling article unreadable", path)
        except ContextReadError:
            _ruling_omission(omissions, "Ruling article stale", path)
    advisory = "; ".join(f"{reason}: {count} (e.g. {example})" for reason, (count, example) in sorted(omissions.items()))
    if not entries and not advisory:
        advisory = f"{RULING_UNAVAILABLE} (empty collection)."
    return _fit_rulings(entries, advisory)


def principles_context(timeout: float) -> str:
    """Read local ruling articles, using the seed statement only when no collection exists."""
    try:
        paths = _ruling_paths()
    except OSError:
        return _ruling_section(["Ruling article unreadable: 1 (collection)."])
    if paths is not None:
        return _read_rulings(paths)
    legacy = _observe(lambda: _legacy_statement(timeout), "Principles")
    return f"{_NO_RULING_COLLECTION}\n{legacy}"


def _legacy_statement(timeout: float) -> str:
    path = _statement_file()
    article = path.read_text(encoding="utf-8") if path is not None else _bridge_article(timeout)
    _utf16_units(article)
    return f"{PRINCIPLE_LABEL}\n{_approved_statement(article)}"


def _fit_legacy_statement(principles: str) -> str:
    prefix = f"{_NO_RULING_COLLECTION}\n{PRINCIPLE_LABEL}\n"
    suffix = f"\n{PRINCIPLE_CLIPPED}"
    room = HOST_CONTEXT_UNITS - _utf16_units(_HOST_OVERFLOW + prefix + suffix)
    return _HOST_OVERFLOW + prefix + _clip_statement(principles.removeprefix(prefix), room) + suffix


def _fit_optional_lines(optional_lines: list[str], units: int) -> list[str]:
    kept: list[str] = []
    for line in optional_lines:
        if line and units + (size := _utf16_units(line) + 1) <= HOST_CONTEXT_UNITS:
            kept.append(line)
            units += size
    return kept


def _fit_context(principles: str, optional_lines: list[str]) -> tuple[str, str]:
    if _utf16_units(principles) > HOST_CONTEXT_UNITS:
        principles = _fit_legacy_statement(principles)
    body = principles.removeprefix(_HOST_OVERFLOW)
    warning = _HOST_OVERFLOW if body != principles else ""
    system_message = ""
    units = _utf16_units(principles)
    if not warning:
        room = HOST_CONTEXT_UNITS - units
        optional_units = sum(_utf16_units(line) + 1 for line in optional_lines if line)
        if room < optional_units:
            warning_units = _utf16_units(_HOST_OVERFLOW)
            if warning_units <= room:
                warning = _HOST_OVERFLOW
                units += warning_units
            else:
                system_message = _HOST_OVERFLOW.rstrip("\n")
    kept = _fit_optional_lines(optional_lines, units)
    return warning + "\n".join([*kept, body]), system_message


def _page(arguments: dict[str, object], timeout: float, instance: str) -> dict[str, Any]:
    bridge = os.environ.get("SOLET_BRIDGE", "solet-bridge")
    envelope = _run([bridge, "call", INBOX_PROCESS, _encode(arguments)], timeout)
    result = _json_object(envelope.get("result"))
    if result.get("success") is not True and result.get("action_status") != "completed":
        raise ContextReadError("BridgeReadFailed")
    data = _json_object(result.get("data"))
    if data.get("recipient_agent_instance_id") != instance:
        raise ContextReadError("IdentityMismatch")
    if data.get("role_section_status") != "ok":
        raise ContextReadError("RoleReadFailed")
    if data.get("role_read_page_status") != "disabled" or data.get("role_read_page_token") is not None:
        raise ContextReadError("ObserverContractMismatch")
    if "next_role_cursor" not in data:
        raise ContextReadError("InvalidResponse")
    horizon = _text(data.get("role_since_created_at"))
    if horizon not in {HORIZON, "1970-01-01T00:00:00", "1970-01-01T00:00:00+00:00"}:
        raise ContextReadError("HorizonMismatch")
    return data


def _roles(page: dict[str, Any]) -> set[str]:
    return {_text(_json_object(row).get("role")) for row in _json_list(page.get("role_read_coverage"))}


def _message_id(entry: dict[str, Any]) -> str:
    return _text(_json_object(entry.get("message")).get("id"))


def _collect_roles(page: dict[str, Any], messages: dict[str, set[str]]) -> None:
    for raw in _json_list(page.get("role_entries")):
        entry = _json_object(raw)
        thread = _text(entry.get("thread_id"))
        role = thread.removeprefix("role:")
        if not thread.startswith("role:") or role not in messages:
            raise ContextReadError("RoleMismatch")
        messages[role].add(_message_id(entry))


def _cursor(value: object, seen: set[str]) -> str:
    cursor = _text(value)
    if cursor in seen:
        raise ContextReadError("RepeatedCursor")
    seen.add(cursor)
    return cursor


def _inbox_arguments() -> tuple[dict[str, object], str]:
    session = os.environ.get("AGENT_SESSION_ID", "")
    instance = os.environ.get("AGENT_INSTANCE_ID", "")
    if not session or not instance or not os.environ.get("SOLET_NAME"):
        raise ContextReadError("MissingIdentity")
    return {
        "agent_session_id": session,
        "observer": True,
        "limit": 100,
        "since": HORIZON,
    }, instance


def _advance_direct(page: dict[str, Any], arguments: dict[str, object], messages: set[str], cursors: set[str]) -> bool:
    messages.update(_message_id(_json_object(row)) for row in _json_list(page.get("entries")))
    if type(page.get("instance_exhausted")) is not bool:
        raise ContextReadError("InvalidResponse")
    done: bool = page["instance_exhausted"]
    if not done:
        arguments.pop("since", None)
        arguments["since_cursor"] = _cursor(page.get("next_since_cursor"), cursors)
    return done


def _advance_roles(
    page: dict[str, Any],
    arguments: dict[str, object],
    messages: dict[str, set[str]],
    cursors: set[str],
) -> bool:
    _collect_roles(page, messages)
    done = page.get("next_role_cursor") is None
    if not done:
        arguments["role_after"] = _cursor(page.get("next_role_cursor"), cursors)
    return done


def _inbox_totals(timeout: float) -> tuple[set[str], dict[str, set[str]]]:
    arguments, instance = _inbox_arguments()
    deadline = time.monotonic() + timeout
    direct: set[str] = set()
    role_messages: dict[str, set[str]] | None = None
    direct_cursors: set[str] = set()
    role_cursors: set[str] = set()
    direct_done = role_done = False
    while not (direct_done and role_done):
        page = _page(arguments, deadline - time.monotonic(), instance)
        roles = _roles(page)
        if role_messages is None:
            role_messages = {role: set() for role in roles}
        if roles != set(role_messages):
            raise ContextReadError("BindingChangedDuringRead")
        if not direct_done:
            direct_done = _advance_direct(page, arguments, direct, direct_cursors)
        if not role_done:
            role_done = _advance_roles(page, arguments, role_messages, role_cursors)
    return direct, role_messages or {}


def inbox_context(timeout: float) -> str:
    """Page both sections within ``timeout``, never acknowledge a page or invent unread semantics."""
    direct, role_messages = _inbox_totals(timeout)
    counts = {role: len(ids) for role, ids in sorted(role_messages.items())}
    return _bounded(
        "Live peer_inbox observer totals (paged observation, not an atomic snapshot).\nCurrent bound roles and pending above role covered mark (display/consumption unknown): " + _encode(counts) + f"\nInstance stored-message count: {len(direct)}; unread: unknown (no platform unread semantics).",
        INBOX_BYTES,
    )


def _observe(reader: Callable[[], str], label: str) -> str:
    try:
        return reader()
    except ContextReadError as error:
        return f"{label} unavailable ({error})."
    except Exception as error:  # noqa: BLE001 -- hook failure must not block startup
        return f"{label} unavailable ({type(error).__name__})."


def _env_less(event: dict[str, Any]) -> Any:
    """Overlay an env-less session's identity; ``None`` under a launcher."""
    try:
        return session_identity.apply(__file__, payload_session_id=str(event.get("session_id") or ""))
    except Exception:  # noqa: BLE001 -- hook failure must not block startup
        return None


def identity_line(identity: Any) -> str:
    """One line naming the overlaid identity and how to claim a role."""
    return f"Fleet identity (env-less session; persisted record keyed by CLAUDE_CODE_SESSION_ID): agent_instance_id={identity.agent_instance_id} agent_session_id={identity.agent_session_id} label={identity.session_label}. Claim a role with: {session_identity.CLAIM_PATH}."


def main() -> int:
    try:
        event = _json_object(json.loads(sys.stdin.read() or "{}"))
    except (AttributeError, OSError, ValueError, ContextReadError):
        event = {}
    if event.get("hook_event_name", "SessionStart") != "SessionStart":
        return 0
    if event.get("source", "startup") not in ACTIVATION_SOURCES:
        return 0
    identity = _env_less(event)
    principles = _observe(lambda: principles_context(READ_SECONDS), "Principles")  # read before the inbox can stall
    inbox = _observe(lambda: inbox_context(READ_SECONDS), "peer_inbox count")
    lines = [identity_line(identity)] if identity is not None else []
    context, system_message = _fit_context(principles, [*lines, inbox])
    output: dict[str, object] = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }
    if system_message:
        output["systemMessage"] = system_message
    print(_encode(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
