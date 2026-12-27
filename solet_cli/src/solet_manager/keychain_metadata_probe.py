"""The one place the solet manager starts ``/usr/bin/security`` (prb_36ad91b4).

A read of a Keychain item's attributes without ``-w`` still prompts the user on an item whose access list does not trust
``/usr/bin/security`` (the macOS log showed one ACL refusal for ``<solet>.postgres_state_management_plugin`` while a smoke ran
the doctor).  So a test process never starts the tool: this function refuses in a test run, before any process, with an
error that names the stub to use.  A real ``solet`` or ``solet-manager`` run is not a test run and takes the same vector it
always took.

Ways through for a test, both named in the refusal:

- a stub at the seam: ``RuntimeSeams(run_security=...)`` (``tests/_step5_support.FakeHost.run_security``) or
  ``collect_credential_copy_advisories(record, attribute_reader=...)`` (the quiet census of ``tests/_doctor_seams``);
- for a solet-manager child process, ``SOLET_MANAGER_KEYCHAIN_PROBE=unqueryable``: the probe says it did not run.

The refusal is a ``RuntimeError``, deliberately not an ``OSError``, ``SubprocessError`` or ``StateConflictError``: the doctor
and the census catch those and would turn the refusal into a quiet "unknown" check.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from .errors import StateConflictError

__all__ = [
    "KEYCHAIN_PROBE_ENV",
    "KeychainProbeRefused",
    "delete_keychain_item",
    "keychain_dates",
    "read_keychain_metadata",
    "test_run_reason",
]

KEYCHAIN_PROBE_ENV = "SOLET_MANAGER_KEYCHAIN_PROBE"
_UNQUERYABLE = "unqueryable"
_SECURITY = "/usr/bin/security"
_SECURITY_TIMEOUT_SECONDS = 10
_ITEM_DATE = re.compile(r'"(cdat|mdat)"<timedate>=[^"\n]*"([^"]*)"')


class KeychainProbeRefused(RuntimeError):  # noqa: N818 - the name the plan, the refusal text and the smoke use; it reads as the refusal it is
    """A test process asked for the real ``security`` tool; use a stub instead."""


def test_run_reason() -> str | None:
    """Why this process is a test run, or ``None`` for a real one."""
    if "unittest" in sys.modules:
        return "the unittest module is loaded"
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if not isinstance(main_file, str):
        return None
    path = Path(main_file)
    if path.name.endswith("_smoke.py") or path.name.startswith("test_"):
        return f"the main script {path.name} is a test"
    if "tests" in path.parent.parts:
        return f"the main script {path} lies under a tests directory"
    return None


def read_keychain_metadata(service: str, account: str) -> subprocess.CompletedProcess[str]:
    """Keychain metadata only -- never ``-w`` -- so no secret value is read; refused in a test run, before any process."""
    return _run_security("find-generic-password", service, account)


def delete_keychain_item(service: str, account: str) -> subprocess.CompletedProcess[str]:
    """Delete one item by service and account, reading no secret; refused in a test run, before any process."""
    return _run_security("delete-generic-password", service, account)


def keychain_dates(completed: subprocess.CompletedProcess[str]) -> dict[str, str]:
    """The creation and modification dates ``security`` printed for one item (``cdat``, ``mdat``), where it printed them."""
    text = f"{completed.stdout}\n{completed.stderr}"
    found = _ITEM_DATE.findall(text)
    return {name: value.replace("\\000", "") for name, value in found}


def _run_security(verb: str, service: str, account: str) -> subprocess.CompletedProcess[str]:
    reason = test_run_reason()
    if reason is not None:
        raise KeychainProbeRefused(
            f"the real security tool was not started for {service!r}: {reason}. "
            f"Stub it: RuntimeSeams(run_security=...) as tests/_step5_support.FakeHost.run_security does, "
            f"collect_credential_copy_advisories(record, attribute_reader=...) or the quiet census of tests/_doctor_seams, "
            f"and for a solet-manager child process {KEYCHAIN_PROBE_ENV}={_UNQUERYABLE}."
        )
    if os.environ.get(KEYCHAIN_PROBE_ENV) == _UNQUERYABLE:
        raise OSError(f"keychain metadata probe disabled by {KEYCHAIN_PROBE_ENV}={_UNQUERYABLE}")
    if not service or not account or service.startswith("-") or account.startswith("-"):
        raise StateConflictError("keychain metadata probe requires a plain service and account")
    return subprocess.run(  # noqa: S603 - closed vector; the two arguments are inventory identities
        (_SECURITY, verb, "-s", service, "-a", account),
        capture_output=True,
        check=False,
        text=True,
        timeout=_SECURITY_TIMEOUT_SECONDS,
        stdin=subprocess.DEVNULL,
    )


if test_run_reason() is not None:
    # A child this test starts inherits the environment; it is not itself a test run and no seam crosses a process.
    os.environ.setdefault(KEYCHAIN_PROBE_ENV, _UNQUERYABLE)
