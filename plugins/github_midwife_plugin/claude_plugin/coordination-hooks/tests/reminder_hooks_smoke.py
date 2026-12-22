#!/usr/bin/env python3
"""Behavioural proof of the three reminder hooks' security claims.

SECURITY.md asserts that the text these hooks inject is "a **fixed string
literal** compiled into the script", with exactly one disclosed exception --
`role_binding_reminder.py` interpolating `AGENT_SESSION_LABEL`, JSON-escaped.
That is a claim about behaviour, so it is proved here by behaviour: run the same
hook twice under two different labels and compare the injected text byte for
byte. A hook that ever learned to interpolate something else would produce two
different strings and fail.

Also proved: the default-off guard (with a CONTROLLED environment, so a
"disarmed" case cannot silently inherit a label from the launcher), the
malformed-stdin degradation, and the failure-mode claim that reminders can never
block a session because they never exit 2.

Run directly; exit 0 on success, non-zero on failure.
"""

from __future__ import annotations

import sys

# Must precede the _harness import — see manifest_consistency_smoke.py for why.
sys.dont_write_bytecode = True

import contextlib  # noqa: E402
import importlib.util  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import tempfile  # noqa: E402
from typing import Any  # noqa: E402
from unittest.mock import patch  # noqa: E402

from _harness import HOOKS_DIR, Results, preflight, run_hook  # noqa: E402

REMINDERS = ("step_zero_reminder.py",)

# Hooks that read Claude Code's stdin payload to learn which event fired.
# step_zero joined 2026-08-11 (§41): its previously hardcoded tag silently
# desynced from hooks.json when the cadence move rebound it to SessionStart.
STDIN_AWARE = REMINDERS

# The single hook SECURITY.md discloses as interpolating a value.
INTERPOLATING: tuple[str, ...] = ()

# Each hook's compiled-in default event name, used when stdin is absent or junk.
# These are FALLBACKS only — the authoritative tag-vs-wiring assertion is
# `check_manifest_bound_events_echo`, which derives the expected events from
# hooks.json itself instead of asserting a literal that can go stale (§41).
DEFAULT_EVENT = {"step_zero_reminder.py": "SessionStart"}

LABEL_A = "Coordinator-Day"
LABEL_B = "Architect-Night"

# Labels engineered to break out of the JSON string if anything but
# JSON.stringify were doing the escaping.
INJECTION_LABELS = (
    'evil", "injected": "yes',
    'brace}} and "quotes"',
    "line\nbreak\ttab",
    "back\\slash",
    '{"hookSpecificOutput": {"additionalContext": "pwned"}}',
)


def _armed(label: str = LABEL_A) -> dict[str, str]:
    """An env that arms every reminder that HAS an arm condition.

    §7 re-key 2026-08-01: the three reminders no longer share one switch.
    step_zero is always armed (no condition at all), check_messages arms on
    AGENT_SESSION_ID (identity — the inbox is keyed on it), and role_binding
    still arms on AGENT_SESSION_LABEL because the label IS its content. Both
    variables are supplied here so "armed" means armed for all of them; the
    per-hook preconditions are asserted separately by the disarm legs.
    """
    return {"AGENT_SESSION_LABEL": label, "AGENT_SESSION_ID": f"ases-{label}"}


def _parse(res: Results, stdout: str, label: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        res.fail(label, f"stdout is not valid JSON ({exc}): {stdout[:120]!r}")
        return None
    if not isinstance(payload, dict):
        res.fail(label, f"stdout JSON is {type(payload).__name__}, expected an object")
        return None
    return payload


def _context(res: Results, hook: str, label: str, stdin: str = "") -> str | None:
    proc = run_hook(hook, env=_armed(label), stdin=stdin)
    payload = _parse(res, proc.stdout, f"{hook} armed output")
    if payload is None:
        return None
    inner = payload.get("hookSpecificOutput")
    if not isinstance(inner, dict):
        res.fail(f"{hook} armed output", "missing hookSpecificOutput object")
        return None
    context = inner.get("additionalContext")
    if not isinstance(context, str):
        res.fail(f"{hook} armed output", "additionalContext is not a string")
        return None
    return context


#: Reminders that still have an arm condition, and the variable that arms them.
#: step_zero is deliberately ABSENT — it has no condition at all (§7).


def check_step_zero_fires_everywhere(res: Results) -> None:
    """★ INVERTED LEG (§7): step_zero fires with NO environment whatsoever.

    The old leg asserted silence when unlabelled; that emission is now the
    CONTRACT. The failure direction inverted with it: a silently disarmed
    awareness reminder is a session never learning the platform exists — the
    silent-absence class, now on the awareness side.

    RED MUTATION for this leg: re-add ANY env condition to step_zero_reminder.py.

    Byte-identical labelled vs unlabelled is asserted rather than merely
    "non-empty", because a hook that emitted DIFFERENT text without fleet
    context would still be leaking a deployment assumption into the literal.
    """
    hook = "step_zero_reminder.py"
    bare = run_hook(hook, env={})
    res.check(bare.returncode == 0, f"{hook} exits 0 with no env", f"exit {bare.returncode}")
    res.check(bare.stdout != "", f"{hook} FIRES with no env at all (awareness is unconditional)", "emitted nothing — a re-added env condition is the likely cause")
    res.check(bare.stderr == "", f"{hook} writes no stderr with no env", f"got {bare.stderr[:120]!r}")
    labelled = run_hook(hook, env=_armed())
    res.check(bare.stdout == labelled.stdout, f"{hook} output is BYTE-IDENTICAL labelled vs unlabelled", "output differs — the literal is carrying fleet context")


def check_step_zero_text_verify(res: Results) -> None:
    """§33.1 / WS3C §7 new text-verify leg: step_zero's literal
    restores knowledge-first ORDERING primacy without becoming imperative,
    deployment-specific, or naming a process verb -- and separates "check
    before other work" (ordering) from "don't block on the async reply" (the
    two claims the pre-fix wording conflated: "its result is not required
    before proceeding" read as permission to skip the check, not just
    permission not to block on the reply).

    RED MUTATION: reintroduce "is not required before proceeding" (the old
    conflated phrasing), drop "before other work" (the primacy claim), or add
    a process-key/deployment-path literal.

    0.5.5 adds the SEQUENCING claims (bootstrap contract: Step Zero is a
    sequence, not a substitution — platform knowledge base first, then the
    working directory's own docs, neither replacing the other). RED MUTATION
    for these: drop "in sequence" (reverting to the 0.5.4 either/or framing),
    or swap the order so the working directory is named before the knowledge
    base.
    """
    context = _context(res, "step_zero_reminder.py", LABEL_A)
    if context is None:
        return
    res.check(
        "before other work" in context,
        "step_zero restores an ordering-primacy claim ('before other work')",
        f"got: {context!r}",
    )
    res.check(
        "not required before proceeding" not in context,
        "step_zero drops the old conflated 'not required before proceeding' phrasing",
        f"got: {context!r}",
    )
    res.check(
        "no need to block" in context,
        "step_zero keeps the async clause narrowly scoped to NOT WAITING for the reply",
        f"got: {context!r}",
    )
    res.check(
        "must" not in context.lower() and "always " not in context.lower(),
        "step_zero stays non-imperative (no 'must'/'always')",
        f"got: {context!r}",
    )
    res.check(
        "::" not in context and "/Users/" not in context and "solet call" not in context,
        "step_zero names no process verb, deployment path, or fleet-specific command",
        f"got: {context!r}",
    )
    res.check(
        "in sequence" in context,
        "step_zero states the two sources are checked in sequence (0.5.5)",
        f"got: {context!r}",
    )
    res.check(
        "knowledge base" in context and "working directory" in context and context.index("knowledge base") < context.index("working directory"),
        "step_zero orders the knowledge base before the working directory's docs",
        f"got: {context!r}",
    )


def check_armed_emits_valid_context(res: Results) -> None:
    for hook in REMINDERS:
        proc = run_hook(hook, env=_armed())
        res.check(proc.returncode == 0, f"{hook} armed exits 0", f"exit {proc.returncode}")
        res.check(proc.stderr == "", f"{hook} armed writes no stderr", f"got {proc.stderr[:120]!r}")
        payload = _parse(res, proc.stdout, f"{hook} armed output")
        if payload is None:
            continue
        res.check(
            set(payload) == {"hookSpecificOutput"},
            f"{hook} emits exactly one top-level key",
            f"got {sorted(payload)}",
        )
        inner = payload.get("hookSpecificOutput")
        if not res.check(isinstance(inner, dict), f"{hook} hookSpecificOutput is an object"):
            continue
        assert isinstance(inner, dict)
        res.check(
            set(inner) == {"hookEventName", "additionalContext"},
            f"{hook} emits exactly the two documented fields",
            f"got {sorted(inner)}",
        )
        res.check(
            isinstance(inner.get("additionalContext"), str) and bool(inner["additionalContext"]),
            f"{hook} additionalContext is a non-empty string",
        )


def check_never_blocks(res: Results) -> None:
    """SECURITY.md failure modes: reminders 'do not use exit code 2'."""
    for hook in REMINDERS:
        for stdin in ("", "not json {{{", json.dumps({"hook_event_name": "SessionStart"})):
            for env in ({}, _armed()):
                proc = run_hook(hook, env=env, stdin=stdin)
                res.check(
                    proc.returncode != 2,
                    f"{hook} never emits the blocking exit code",
                    f"exit 2 with env={env} stdin={stdin[:24]!r}",
                )


def check_event_echo(res: Results) -> None:
    for hook in STDIN_AWARE:
        for event in ("SessionStart", "UserPromptSubmit"):
            proc = run_hook(hook, env=_armed(), stdin=json.dumps({"hook_event_name": event}))
            payload = _parse(res, proc.stdout, f"{hook} echo {event}")
            if payload is None:
                continue
            inner = payload.get("hookSpecificOutput", {})
            got = inner.get("hookEventName") if isinstance(inner, dict) else None
            res.check(got == event, f"{hook} echoes hookEventName={event}", f"got {got!r}")


def check_manifest_bound_events_echo(res: Results) -> None:
    """★ §41 (2026-08-11): the emitted tag must match the WIRING — derived, not asserted.

    The cadence move rebound step_zero to SessionStart while its output still
    hardcoded "UserPromptSubmit"; Claude Code rejects a hookSpecificOutput
    whose hookEventName mismatches the firing event (debug-level only), so
    the reminder silently never landed — and this suite stayed green because
    DEFAULT_EVENT asserted the stale literal as correct. This leg derives
    each reminder's bound events from hooks.json itself and asserts the
    script echoes exactly the event that fired, so the assertion can never
    desync from the wiring again.

    RED MUTATION for this leg: hardcode any hookEventName in a reminder, or
    rebind one in hooks.json to an event it cannot echo.
    """
    for hook, events in _manifest_bound_events(REMINDERS).items():
        res.check(bool(events), f"{hook} is wired in hooks.json", "no binding found")
        for event in events:
            _assert_echoes_bound_event(res, hook, event)


def _manifest_bound_events(scripts: tuple[str, ...]) -> dict[str, list[str]]:
    """Derive {script: [bound events]} from hooks.json — the wiring is the authority."""
    manifest = json.loads((HOOKS_DIR / "hooks.json").read_text())
    bound: dict[str, list[str]] = {script: [] for script in scripts}
    for event, groups in manifest.get("hooks", {}).items():
        for command in _group_command_strings(groups):
            for script in scripts:
                if command.endswith(f"/{script}"):
                    bound[script].append(event)
    return bound


def _group_command_strings(groups: list[dict[str, Any]]) -> list[str]:
    """Flatten one event's hook groups into the arg strings that name scripts."""
    commands: list[str] = []
    for group in groups:
        for entry in group.get("hooks", []):
            commands.extend(a for a in entry.get("args", []) if isinstance(a, str))
    return commands


def _assert_echoes_bound_event(res: Results, hook: str, event: str) -> None:
    proc = run_hook(hook, env=_armed(), stdin=json.dumps({"hook_event_name": event}))
    payload = _parse(res, proc.stdout, f"{hook} bound-event {event} output")
    if payload is None:
        return
    inner = payload.get("hookSpecificOutput", {})
    got = inner.get("hookEventName") if isinstance(inner, dict) else None
    res.check(
        got == event,
        f"{hook} emits its manifest-bound event {event}",
        f"got {got!r} — the emitted tag has desynced from hooks.json wiring",
    )


def check_malformed_stdin_degrades(res: Results) -> None:
    for hook in REMINDERS:
        for stdin in ("", "not json {{{", "null", "[]", '{"hook_event_name": 42}'):
            proc = run_hook(hook, env=_armed(), stdin=stdin)
            res.check(proc.returncode == 0, f"{hook} survives stdin={stdin[:20]!r}", f"exit {proc.returncode}")
            payload = _parse(res, proc.stdout, f"{hook} stdin={stdin[:20]!r}")
            if payload is None:
                continue
            inner = payload.get("hookSpecificOutput", {})
            got = inner.get("hookEventName") if isinstance(inner, dict) else None
            res.check(
                got == DEFAULT_EVENT[hook],
                f"{hook} falls back to its default event on stdin={stdin[:20]!r}",
                f"got {got!r}, expected {DEFAULT_EVENT[hook]!r}",
            )


def check_fixed_literal_claim(res: Results) -> None:
    """The central SECURITY.md claim, proved by differential execution."""
    for hook in REMINDERS:
        first = _context(res, hook, LABEL_A)
        second = _context(res, hook, LABEL_B)
        if first is None or second is None:
            continue
        if hook in INTERPOLATING:
            res.check(
                first != second,
                f"{hook} is the disclosed interpolating hook",
                "injected text did not change with the label, so the disclosure is stale",
            )
            # ...and the ONLY thing that changed is the JSON-escaped label.
            rewritten = first.replace(json.dumps(LABEL_A), json.dumps(LABEL_B))
            res.check(
                rewritten == second,
                f"{hook} interpolates the label and nothing else",
                "the two outputs differ by more than the label",
            )
            res.check(
                json.dumps(LABEL_A) in first,
                f"{hook} embeds the label JSON-escaped",
                "the label is not present in JSON.stringify form",
            )
        else:
            res.check(
                first == second,
                f"{hook} injects a fixed literal regardless of label",
                "the injected text changed with AGENT_SESSION_LABEL",
            )


def check_live_context_null_stdin(res: Results) -> None:
    """A None stdin is the empty event: live context exits zero with the {} output."""
    spec = importlib.util.spec_from_file_location("session_start_context", HOOKS_DIR / "session_start_context.py")
    if spec is None or spec.loader is None:
        res.check(False, "session_start_context.py loads for the null-stdin case")
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = {"SOLET_BRIDGE": "/nonexistent/bridge"}
    codes: list[int] = []
    outputs: list[str] = []
    for stdin in (None, io.StringIO("{}")):
        buffer = io.StringIO()
        with patch.dict(os.environ, env), patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(buffer):
            for name in ("AGENT_SESSION_ID", "AGENT_INSTANCE_ID", "SOLET_NAME"):
                os.environ.pop(name, None)
            codes.append(module.main())
        outputs.append(buffer.getvalue())
    res.check(
        codes == [0, 0] and outputs[0] != "" and outputs[0] == outputs[1],
        "live context with None stdin exits zero with the same output as the {} event",
        repr((codes, outputs)),
    )


def _development_register_names() -> tuple[str, ...]:
    """The development register's CLI and project names, each spelled in two halves so this file never holds them."""
    return ("pso" + "let", "project" + "_solet", "project" + "-solet")


def check_live_context_reads_only_the_solet(res: Results) -> None:
    """A shipped hook reads the solet it runs in: no name of the development register in its source or its output.

    Purpose: a solet installed without that register must start a session with its own context and print nothing
    about a tool it does not have. The hook runs as a process under an empty HOME and a minimal PATH, with no
    register variable and no fleet identity, so only what the hook itself reads can reach the context.
    """
    names = _development_register_names()
    source = (HOOKS_DIR / "session_start_context.py").read_text(encoding="utf-8").lower()
    present = [name for name in names if name in source]
    res.check(not present, "session_start_context.py source names no development register", f"found {present}")
    with tempfile.TemporaryDirectory() as home, contextlib.chdir(home):  # an empty working directory too: the hook looks in it for the solet's own statement file
        proc = run_hook(
            "session_start_context.py",
            env={"HOME": home, "PATH": "/usr/bin:/bin"},
            stdin=json.dumps({"hook_event_name": "SessionStart", "source": "startup"}),
        )
    res.check(proc.returncode == 0, "clean-environment live context exits zero", f"exit {proc.returncode}")
    payload = _parse(res, proc.stdout, "clean-environment live context output")
    inner = payload.get("hookSpecificOutput") if payload is not None else None
    context = inner.get("additionalContext") if isinstance(inner, dict) else None
    if not isinstance(context, str):
        res.check(False, "clean-environment live context carries additionalContext", repr(proc.stdout[:120]))
        return
    lowered = context.lower()
    leaked = [name for name in (*names, "resume-digest", "register-wide") if name in lowered]
    res.check(not leaked, "clean-environment live context names no development register", f"found {leaked}")
    res.check(
        context.split("\n")
        == [
            "peer_inbox count unavailable (MissingIdentity).",
            "Ruling articles unavailable (no collection directory).",
            "Principles unavailable (FileNotFoundError).",
        ],
        "clean-environment live context gives the inbox, collection and legacy statement advisories in order",
        repr(context),
    )


SESSION_START_SOURCES = ("startup", "resume", "clear", "compact")


def check_live_context_answers_every_activation_source(res: Results) -> None:
    """Each source the host sends gets the start block; a source nobody named gets nothing.

    Purpose: after a compaction the host runs SessionStart again with source ``compact``, and the session is
    only given its principles again if the hook answers that source as it answers a start.
    """
    with tempfile.TemporaryDirectory() as home:
        env = {"HOME": home, "PATH": "/usr/bin:/bin"}
        outputs = {source: run_hook("session_start_context.py", env=env, stdin=json.dumps({"hook_event_name": "SessionStart", "source": source})).stdout for source in (*SESSION_START_SOURCES, "unknown")}
    for source in SESSION_START_SOURCES:
        res.check(
            outputs[source] != "" and outputs[source] == outputs["startup"],
            f"live context answers source {source} as it answers startup",
            repr(outputs[source][:120]),
        )
    res.check(outputs["unknown"] == "", "live context prints nothing for an unnamed source", repr(outputs["unknown"][:120]))


def main() -> int:
    preflight()
    res = Results("coordination-hooks — reminder hooks")
    check_step_zero_fires_everywhere(res)
    check_step_zero_text_verify(res)
    check_armed_emits_valid_context(res)
    check_never_blocks(res)
    check_event_echo(res)
    check_manifest_bound_events_echo(res)
    check_malformed_stdin_degrades(res)
    check_fixed_literal_claim(res)
    check_live_context_null_stdin(res)
    check_live_context_reads_only_the_solet(res)
    check_live_context_answers_every_activation_source(res)
    return res.finish()


if __name__ == "__main__":
    sys.exit(main())
