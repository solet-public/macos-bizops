"""Salesforce CLI executor — full delegation; the CLI keeps every org's session.

Operator-ratified 2026-07-14 (replacing the sf-CLI session-borrow client
factory — dead on current CLI releases: verified live against CLI 2.142.7
that `sf org display --json` now returns the literal string `"[REDACTED] Use
'sf org auth show-access-token' to view"` for `accessToken`, unconditionally,
even without `--verbose`). Every verb shells out to the `sf` CLI itself —
`data query/get/delete`, `sobject describe`, `org display` via the standard
`--json` envelope, and `api request rest` (beta — see the create/update/
list_sobjects note in `record_actions.py`) for the calls that need an
arbitrary JSON body. The CLI's own session for each org is the durable
credential and stays inside the CLI process; this plugin never reads or
holds a session. A login secret the operator stored in the vault passes
through this process only inside the login call that hands it to the CLI
(``org_secrets.py``). There is therefore no session to expire
from OUR point of view — a CLI invocation either succeeds (the CLI refreshed
whatever it needed to, transparently) or fails with a classified fault, never
a mid-flight "expired session" this process must detect and retry.

Foreign-target invariant: each bound org is verified exactly once per
process lifetime, lazily, on first use — `org display --json`'s resolved
`instanceUrl` host must equal that binding's `instance_host` pin, or the
verification fails loudly. The CLI's local alias cache can hold many org
sessions; the pin guarantees each executor only ever talks to the org it was
bound to. One executor serves one org (``orgs.py`` keeps one per binding).

Every child process gets an explicit environment with ``SF_TEMP_SHOW_SECRETS``
false, so the CLI masks access tokens, passwords and SFDX auth URLs in its own
output whatever the solet's environment says. An org that logged in with a
JWT key held in the vault carries a ``CallCredential``: the key file exists on
disk only while one CLI call for that org runs (``org_secrets.py``).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Generator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from typing import Any, Protocol
from urllib.parse import urlparse

from .app_config import SalesforceOrgConfig
from .constants import (
    CLI_RESPONSE_HEADER_NAMES,
    DEFAULT_API_VERSION,
    DEFAULT_SF_CLI_PATH,
    ERROR_API_ERROR,
    ERROR_AUTH_FAILED,
    ERROR_NOT_CONFIGURED,
    ERROR_PROVISION_CONSENT_REQUIRED,
    SF_CLI_EXIT_COMMAND_NOT_FOUND,
    SF_CLI_TIMEOUT_SECONDS,
    SF_SHOW_SECRETS_ENV,
)
from .errors import SalesforceCliCallError, SalesforceServiceError

_HOMEBREW_GUARD_ENV = {
    "HOMEBREW_NO_AUTO_UPDATE": "1",
    "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1",
    "HOMEBREW_NO_INSTALL_UPGRADE": "1",
}


class OrgConfigSource(Protocol):
    """Supplies the one org an executor talks to: its CLI target and pinned host."""

    def load(self) -> SalesforceOrgConfig: ...


class CallCredential(Protocol):
    """A credential the CLI reads from disk during a call (a JWT key file)."""

    def present(self) -> AbstractContextManager[object]: ...


def cli_environment(overrides: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child environment for every sf call: inherited, secrets display forced off."""
    return {**os.environ, SF_SHOW_SECRETS_ENV: "false", **(overrides or {})}


class SalesforceCliExecutor:
    """Runs `sf` CLI verbs against one bound org; parses JSON results.

    Lazily verifies the org binding (host pin) on first use and caches it for
    the process lifetime — there is nothing to rebuild afterward, since the
    CLI manages its own credential refresh internally.
    """

    def __init__(
        self,
        app_config_loader: OrgConfigSource,
        *,
        api_version: str = DEFAULT_API_VERSION,
        sf_cli_path: str = DEFAULT_SF_CLI_PATH,
        credential: CallCredential | None = None,
    ) -> None:
        self._loader = app_config_loader
        self._api_version = api_version
        self._sf_cli_path = sf_cli_path
        self._credential = credential
        self._target_org: str | None = None
        self._username: str = ""

    @property
    def api_version(self) -> str:
        """The pinned API version this executor targets."""
        return self._api_version

    @property
    def sf_cli_path(self) -> str:
        """The sf CLI binary path this executor invokes."""
        return self._sf_cli_path

    @property
    def username(self) -> str:
        """Username of the verified org binding ('' before first call)."""
        return self._username

    def probe_cli(self) -> dict[str, object]:
        """Return a local, credential-free ``sf --version`` capability verdict."""
        configured_path = self._sf_cli_path
        executable_path = configured_path if os.path.isabs(configured_path) and os.path.isfile(configured_path) and os.access(configured_path, os.X_OK) else shutil.which(configured_path)
        if executable_path is None:
            return {
                "executable_path": "",
                "version": "",
                "executable": False,
                "configured": False,
            }
        try:
            completed = subprocess.run(
                [executable_path, "--version"],
                capture_output=True,
                text=True,
                timeout=SF_CLI_TIMEOUT_SECONDS,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return {
                "executable_path": executable_path,
                "version": "",
                "executable": False,
                "configured": False,
            }
        version = completed.stdout.strip().splitlines()[0] if completed.returncode == 0 and completed.stdout.strip() else ""
        return {
            "executable_path": executable_path,
            "version": version,
            "executable": bool(version),
            "configured": (bool(version) and os.path.isabs(configured_path) and os.path.realpath(configured_path) == os.path.realpath(executable_path)),
        }

    def provision_cli(self, *, acknowledge_system_change: bool) -> dict[str, object]:
        """Install the reviewed ``sf`` formula only when the local probe is unsatisfied.

        This method owns no configuration persistence: its caller binds the verified
        absolute executable through the plugin's ordinary config-update path.
        """

        observed = self.probe_cli()
        if _cli_observation_has_executable(observed):
            return {
                "provisioned": False,
                "reason": "already_present",
                "executable_path": observed["executable_path"],
                "version": observed["version"],
            }
        if not acknowledge_system_change:
            raise SalesforceServiceError(
                ERROR_PROVISION_CONSENT_REQUIRED,
                "Explicit acknowledgement is required before Homebrew may install sf and its declared Node closure.",
            )
        brew = _homebrew_executable()
        _require_sf_install_plan(brew)
        _install_sf_formula(brew)
        self._sf_cli_path = "sf"
        verified = self.probe_cli()
        if not _cli_observation_has_executable(verified):
            raise SalesforceServiceError(
                ERROR_NOT_CONFIGURED,
                "The installed sf executable did not pass its required version probe.",
            )
        return {
            "provisioned": True,
            "reason": "installed",
            "executable_path": verified["executable_path"],
            "version": verified["version"],
        }

    @property
    def target_org(self) -> str:
        """The verified CLI target (alias or username) of this executor's org."""
        return self._ensure_verified()

    @property
    def credential(self) -> CallCredential | None:
        """This org's on-disk credential for a call, if its login used a vault-held JWT key."""
        return self._credential

    def run_json(
        self,
        argv_tail: list[str],
        *,
        env_overrides: Mapping[str, str] | None = None,
        target_flag: str = "--target-org",
        timeout: float = SF_CLI_TIMEOUT_SECONDS,
        stdin_text: str | None = None,
        allow_partial: bool = False,
    ) -> Any:
        """Run `sf <argv_tail...> <target_flag> <org> --json`; return the `result` payload.

        ``target_flag`` is ``--target-dev-hub`` when this org is the Dev Hub a
        scratch org is created from. ``allow_partial`` accepts a `result`
        printed with a non-zero exit (the CLI's exit 68: work still running).
        """
        target_org = self._ensure_verified()
        argv = [self._sf_cli_path, *argv_tail, target_flag, target_org, "--json"]
        completed = self._invoke(argv, env_overrides, target_org, timeout=timeout, stdin_text=stdin_text)
        return parse_envelope(completed, target_org, allow_partial=allow_partial)

    def run_unverified_json(
        self,
        argv_tail: list[str],
        *,
        env_overrides: Mapping[str, str] | None = None,
        timeout: float = SF_CLI_TIMEOUT_SECONDS,
        stdin_text: str | None = None,
        allow_partial: bool = False,
    ) -> Any:
        """Run `sf <argv_tail...> --json` with this org's credential but no session check.

        For calls that must work when the session is gone (logout) or that
        name their org themselves (resuming a scratch org from the CLI's
        cache). The caller supplies every flag; no target is appended.
        """
        argv = [self._sf_cli_path, *argv_tail, "--json"]
        label = self._loader.load().target_org
        completed = self._invoke(argv, env_overrides, label, timeout=timeout, stdin_text=stdin_text)
        return parse_envelope(completed, label, allow_partial=allow_partial)

    def display(self) -> dict[str, Any]:
        """`org display` for this org after the pin check (the auth envelope is the caller's to trim).

        On first use the verifying call is this call, so the org is read once.
        """
        result = self._verify_org_binding(self._loader.load()) if self._target_org is None else self.run_json(["org", "display"])
        if not isinstance(result, dict):
            raise SalesforceCliCallError("", "sf CLI org display returned an unexpected result shape")
        return result

    def prime_verification(self, display_result: Any) -> None:
        """Apply the first-use check to an `org display` result the caller already holds.

        The same field and pin checks as the lazy verification, without a
        second `org display` call.
        """
        config = self._loader.load()
        login_hint = f"run: sf org login web --alias {config.target_org}"
        _instance_url, username = _extract_org_display_fields(display_result, config.target_org, login_hint)
        _require_pinned_host(_instance_url, config.instance_host)
        self._username = username
        self._target_org = config.target_org

    def run_rest(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | str | bytes | None = None,
        raw_response: bool = False,
        headers: Mapping[str, str] | None = None,
        structured_response: bool = False,
    ) -> Any:
        """Run `sf api request rest <path> --method <method> [--body @file]`.

        Used only where the stable `data create/update record --values`
        mini-language is unsafe for arbitrary field content (see
        `record_actions.py`). Existing actions parse the raw response;
        ``structured_response=True`` parses the CLI's ``--include`` transcript,
        preserving vendor status/headers/body even for 4xx/5xx responses.

        ``raw_response=True`` skips JSON-decoding a successful response and
        returns the CLI's raw stdout text instead — Bulk v2's
        successfulResults/failedResults/unprocessedrecords endpoints return
        CSV bodies, not JSON (``bulk_actions.bulk_job_results``). Error
        responses are still parsed as the usual REST error array either way.
        """
        target_org = self._ensure_verified()
        with _json_body_file(body) as body_path:
            argv = [
                self._sf_cli_path,
                "api",
                "request",
                "rest",
                path,
                "--method",
                method,
                "--target-org",
                target_org,
            ]
            if body_path is not None:
                argv += ["--body", f"@{body_path}"]
            for name, value in (headers or {}).items():
                argv += ["--header", f"{name}:{value}"]
            if structured_response:
                argv.append("--include")
                completed = self._invoke(argv, {"NO_COLOR": "1", "FORCE_COLOR": "0"}, target_org, decode_errors="replace")
            else:
                completed = self._invoke(argv, None, target_org)
        if structured_response:
            return _parse_included_response(completed.stdout)
        if raw_response:
            return _parse_rest_response_raw(completed, target_org)
        return _parse_rest_response(completed, target_org)

    def stream_rest(self, method: str, path: str, output_path: str, *, headers: Mapping[str, str] | None = None) -> None:
        """Run `sf api request rest <path> --stream-to-file <output_path>`.

        The CLI pipes the response bytes to the file unchanged, so binary
        bodies (ContentVersion ``VersionData``) survive, which the text
        ``--include`` transcript cannot carry. The CLI prints no status or
        headers in this mode, so the caller proves the written bytes against
        vendor metadata (size and checksum) before keeping them. A non-zero
        exit is a failed download; its text is not echoed because it can name
        the org host.
        """
        target_org = self._ensure_verified()
        argv = [self._sf_cli_path, "api", "request", "rest", path, "--method", method, "--target-org", target_org, "--stream-to-file", output_path]
        for name, value in (headers or {}).items():
            argv += ["--header", f"{name}:{value}"]
        completed = self._invoke(argv, {"NO_COLOR": "1", "FORCE_COLOR": "0"}, target_org, decode_errors="replace")
        if completed.returncode != 0:
            raise SalesforceServiceError(ERROR_API_ERROR, "The sf CLI did not complete the download; no file was kept.")

    def _ensure_verified(self) -> str:
        target = self._target_org
        if target is None:
            config = self._loader.load()
            self._verify_org_binding(config)
            target = config.target_org
        return target

    def _verify_org_binding(self, config: SalesforceOrgConfig) -> Any:
        argv = [self._sf_cli_path, "org", "display", "--target-org", config.target_org, "--json"]
        completed = self._invoke(argv, None, config.target_org)
        login_hint = f"run: sf org login web --alias {config.target_org}"
        try:
            result = parse_envelope(completed, config.target_org)
        except (SalesforceServiceError, SalesforceCliCallError) as exc:
            raise SalesforceServiceError(
                ERROR_AUTH_FAILED,
                f"no live sf CLI session for org {config.target_org!r} — {login_hint}",
            ) from exc
        self.prime_verification(result)
        return result

    def _invoke(
        self,
        argv: list[str],
        env_overrides: Mapping[str, str] | None,
        target_org: str,
        *,
        decode_errors: str = "strict",
        timeout: float = SF_CLI_TIMEOUT_SECONDS,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """One CLI call for this org, with its credential on disk for the call's length."""
        credentials = (self._credential,) if self._credential is not None else ()
        return invoke_cli(argv, label=target_org, env_overrides=env_overrides, decode_errors=decode_errors, timeout=timeout, stdin_text=stdin_text, credentials=credentials)


def invoke_cli(
    argv: list[str],
    *,
    label: str,
    env_overrides: Mapping[str, str] | None = None,
    decode_errors: str = "strict",
    timeout: float = SF_CLI_TIMEOUT_SECONDS,
    stdin_text: str | None = None,
    credentials: tuple[CallCredential, ...] = (),
) -> subprocess.CompletedProcess[str]:
    """Run one sf command: fixed argv, no shell, the secrets display forced off.

    The only interpolated values are operator config (binary path, org target,
    API path) and caller content passed as argv elements or tempfiles, never
    shell-joined text. A secret reaches the CLI only through ``stdin_text``,
    ``env_overrides`` or a credential file that exists while the call runs,
    never argv. ``label`` names the org in a timeout message.
    """
    try:
        with ExitStack() as stack:
            for credential in credentials:
                stack.enter_context(credential.present())
            return subprocess.run(  # noqa: S603 — fixed argv, operator-config binary
                argv,
                capture_output=True,
                text=True,
                errors=decode_errors,
                timeout=timeout,
                check=False,
                env=cli_environment(env_overrides),
                input=stdin_text,
            )
    except FileNotFoundError as exc:
        raise SalesforceServiceError(
            ERROR_NOT_CONFIGURED,
            (f"sf CLI not found at {argv[0]!r}. Install the standalone bundle and pin its absolute path via the plugin config key 'sf_cli_path'."),
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise SalesforceServiceError(
            ERROR_AUTH_FAILED,
            (f"sf CLI did not answer within {timeout:.0f}s for org {label!r}."),
        ) from exc


def run_cli_json(
    sf_cli_path: str,
    argv_tail: list[str],
    *,
    label: str,
    env_overrides: Mapping[str, str] | None = None,
    timeout: float = SF_CLI_TIMEOUT_SECONDS,
    stdin_text: str | None = None,
    credentials: tuple[CallCredential, ...] = (),
    allow_partial: bool = False,
) -> Any:
    """`sf <argv_tail...> --json` for a call that names its own org, or none (login, org list)."""
    completed = invoke_cli([sf_cli_path, *argv_tail, "--json"], label=label, env_overrides=env_overrides, timeout=timeout, stdin_text=stdin_text, credentials=credentials)
    return parse_envelope(completed, label, allow_partial=allow_partial)


def _cli_observation_has_executable(observed: dict[str, object]) -> bool:
    """Accept a probe result only when its resolved executable and version are sound."""

    executable_path = observed.get("executable_path")
    version = observed.get("version")
    return observed.get("executable") is True and isinstance(executable_path, str) and os.path.isabs(executable_path) and isinstance(version, str) and bool(version)


def _homebrew_executable() -> str:
    """Resolve the only supported package manager before any sf mutation."""

    brew = shutil.which("brew")
    if brew is None or not os.path.isabs(brew):
        raise SalesforceServiceError(
            ERROR_NOT_CONFIGURED,
            "Homebrew must resolve to an absolute executable before sf can be provisioned.",
        )
    return brew


def _require_sf_install_plan(brew: str) -> None:
    """Require Homebrew's dry-run to match the reviewed sf and Node closure."""

    dry_run = _run_sf_homebrew(
        brew,
        ("install", "--dry-run", "sf"),
        "Homebrew could not produce the reviewed sf installation plan.",
    )
    if dry_run.returncode != 0 or not _sf_install_plan_is_exact(f"{dry_run.stdout}\n{dry_run.stderr}"):
        raise SalesforceServiceError(
            ERROR_NOT_CONFIGURED,
            "Homebrew proposed a mutation outside the approved sf and Node package closure.",
        )


def _install_sf_formula(brew: str) -> None:
    """Install exactly the package set admitted by the preceding dry-run."""

    installed = _run_sf_homebrew(
        brew,
        ("install", "sf"),
        "Homebrew could not complete the approved sf installation.",
    )
    if installed.returncode != 0:
        raise SalesforceServiceError(
            ERROR_NOT_CONFIGURED,
            "Homebrew did not complete the approved sf installation.",
        )


def _run_sf_homebrew(brew: str, args: tuple[str, ...], failure_message: str) -> subprocess.CompletedProcess[str]:
    """Run one guarded sf Homebrew vector and normalize launch failures."""

    environment = {**os.environ, **_HOMEBREW_GUARD_ENV}
    try:
        return subprocess.run(
            [brew, *args],
            capture_output=True,
            text=True,
            timeout=SF_CLI_TIMEOUT_SECONDS,
            check=False,
            env=environment,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise SalesforceServiceError(ERROR_NOT_CONFIGURED, failure_message) from exc


def _sf_install_plan_is_exact(output: str) -> bool:
    """Accept exactly the reviewed ``sf`` formula and its declared Node closure."""

    lines = [line.strip() for line in output.splitlines()]
    if _sf_plan_has_prohibited_mutation(lines, {"sf", "node"}):
        return False
    return _sf_install_items(lines) == {"sf", "node"}


def _sf_plan_has_prohibited_mutation(lines: list[str], parents: set[str]) -> bool:
    """Reject any unreviewed mutation kind; formula-required upgrades of the closure's dependencies are the install."""

    prohibited = ("Would reinstall", "Would remove", "Would unlink")
    return any(line.startswith(prohibited) for line in lines) or not _dependency_upgrades_are_reviewed(lines, parents)


_UPGRADE_DEPENDENCY_HEADER = re.compile(r"^Would upgrade (?P<count>[1-9][0-9]*) dependenc(?:y|ies) for (?P<parent>.+):$")
_UPGRADE_ITEM = re.compile(r"^[a-z0-9][a-z0-9@._+/-]*(?:\s+[0-9][A-Za-z0-9@._+/-]*)?$")


def _upgrade_block_is_reviewed(header: re.Match[str], followers: list[str]) -> bool:
    """A block's items run to the next ``Would`` heading and must match its declared count."""

    items = [item for item in itertools.takewhile(lambda line: not line.startswith("Would "), followers) if item]
    return len(items) == int(header["count"]) and all(_UPGRADE_ITEM.fullmatch(item) for item in items)


def _dependency_upgrades_are_reviewed(lines: list[str], parents: set[str]) -> bool:
    """Allow only complete ``Would upgrade N dependencies for <parent>:`` blocks of the requested closure."""

    for index, line in enumerate(lines):
        if not line.startswith("Would upgrade"):
            continue
        header = _UPGRADE_DEPENDENCY_HEADER.fullmatch(line)
        if header is None or header["parent"] not in parents or not _upgrade_block_is_reviewed(header, lines[index + 1 :]):
            return False
    return True


def _sf_install_items(lines: list[str]) -> set[str] | None:
    """Extract the one declared Salesforce formula closure from a dry-run."""

    headers = [index for index, line in enumerate(lines) if line.startswith("Would install")]
    if len(headers) != 1 or lines[headers[0]] != "Would install 2 formulae:":
        return None
    items: list[str] = []
    for line in lines[headers[0] + 1 :]:
        if line.startswith("Would "):
            break
        if line and not line.startswith("==>"):
            items.append(line)
    item_set = set(items)
    return item_set if len(items) == len(item_set) == 2 else None


def parse_envelope(completed: subprocess.CompletedProcess[str], target_org: str, *, allow_partial: bool = False) -> Any:
    """Parse the standard `--json` envelope (`data`/`sobject`/`org` commands).

    With ``allow_partial`` a `result` printed with a non-zero exit is still the
    answer: `org resume sandbox` prints the SandboxProcess and exits 68 while
    the copy is running.
    """
    payload = _decode_json(completed.stdout)
    if completed.returncode == 0:
        if isinstance(payload, dict) and "result" in payload:
            return payload["result"]
        raise SalesforceCliCallError("", "sf CLI returned an unexpected --json envelope shape")
    _refuse_stale_cli(completed.returncode, payload)
    if not isinstance(payload, dict):
        raise SalesforceServiceError(
            ERROR_AUTH_FAILED,
            f"sf CLI command failed for org {target_org!r} with no parseable output.",
        )
    if allow_partial and "result" in payload:
        return payload["result"]
    code, message = _error_fields_from_envelope(payload)
    actions = payload.get("actions")
    raise SalesforceCliCallError(code, message, tuple(action for action in actions if isinstance(action, str)) if isinstance(actions, list) else ())


def _refuse_stale_cli(returncode: int, payload: Any) -> None:
    """Name an installed CLI that does not take the command or an option passed to it."""
    if returncode == SF_CLI_EXIT_COMMAND_NOT_FOUND:
        raise SalesforceServiceError(ERROR_API_ERROR, "The installed sf CLI does not have the command this plugin runs.")
    if not isinstance(payload, dict):
        return
    _, message = _error_fields_from_envelope(payload)
    if message.startswith("Nonexistent flag"):
        raise SalesforceServiceError(ERROR_API_ERROR, f"The installed sf CLI does not accept an option this plugin passes ({message.splitlines()[0]}).")


def _included_body(lines: list[str]) -> tuple[dict[str, str], str, bool]:
    """Retain uncertainty when printed body text could be mistaken for headers."""
    headers: dict[str, str] = {}
    known_block = True
    for index, line in enumerate(lines):
        if not line.strip():
            return headers, "".join(lines[index + 1 :]), known_block
        header = re.fullmatch(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*(.*)", line.rstrip("\r\n"))
        if header is None:
            text = "".join(lines[index:])
            # Explicit Main ruling: a complete final-line JSON object/array is
            # the sole no-separator body exception. Scalars and pretty-printed
            # containers remain opaque; never infer a boundary from their suffix.
            container = len(text.splitlines()) == 1 and isinstance(_decode_json(text), (dict, list))
            return headers, text, known_block and container
        name = header[1].lower()
        # Unknown or duplicate names could be a header-like body prefix. These
        # are parsing premises only; unfamiliar vendor output is never refused.
        known_block = known_block and name in CLI_RESPONSE_HEADER_NAMES and name not in headers
        headers[name] = header[2]
    # EOF supplies no separator proof, even if every printed line resembles a
    # familiar header. Such a line may be vendor body text; retain all output.
    return headers, "", False


def _printed_body_value(text: str) -> Any:
    """Decode only a selected body; an undecodable body stays text."""
    text = text.removesuffix("\n").removesuffix("\r")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _parse_included_response(transcript: str) -> dict[str, Any]:
    """Preserve HTTP errors as responses, regardless of the CLI exit status."""
    lines = transcript.splitlines(keepends=True)
    status_line = re.fullmatch(r"HTTP/\S+ ([0-9]{3})(?: .*)?", lines[0].rstrip("\r\n")) if lines else None
    status = int(status_line[1]) if status_line else None
    headers, text, proven = _included_body(lines[1:]) if status_line else ({}, transcript, False)
    decoded = _printed_body_value(text)
    result = {"statusCode": status, "headers": headers, "body": decoded if proven else transcript}
    if not proven:
        result["body_advisory"] = "The printed header/body boundary is uncertain. The body preserves the entire printed text; status is unknown if no HTTP status line was printed."
        result["transcript"] = transcript
        # In-process only: the typed-boundary proof reads it; never returned.
        result["_decoded_body"] = decoded
    if "\ufffd" in transcript:
        result["encoding_advisory"] = "The CLI transcript contains Unicode replacement characters; original response bytes are unavailable."
    return result


def _parse_rest_response(completed: subprocess.CompletedProcess[str], target_org: str) -> Any:
    """Parse `api request rest` output — no `--json` envelope; raw body or raw error array."""
    if completed.returncode == 0:
        text = completed.stdout.strip()
        return _decode_json(text) if text else None
    raise _rest_error(completed, target_org)


def _parse_rest_response_raw(completed: subprocess.CompletedProcess[str], target_org: str) -> str:
    """Parse `api request rest` output without JSON-decoding a successful body (CSV bodies)."""
    if completed.returncode == 0:
        return completed.stdout
    raise _rest_error(completed, target_org)


def _rest_error(completed: subprocess.CompletedProcess[str], target_org: str) -> Exception:
    payload = _decode_json(completed.stdout)
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        first = payload[0]
        code = first.get("errorCode")
        message = first.get("message")
        return SalesforceCliCallError(
            code if isinstance(code, str) else "",
            message if isinstance(message, str) else "",
        )
    return SalesforceServiceError(
        ERROR_AUTH_FAILED,
        f"sf CLI command failed for org {target_org!r} with no parseable output.",
    )


def _error_fields_from_envelope(payload: dict[str, Any]) -> tuple[str, str]:
    data = payload.get("data")
    if isinstance(data, dict):
        code = data.get("errorCode")
        message = data.get("message")
        if isinstance(code, str) and code:
            return code, message if isinstance(message, str) else ""
    name = payload.get("name")
    message = payload.get("message")
    return (name if isinstance(name, str) else ""), (message if isinstance(message, str) else "")


def _decode_json(text: str) -> Any:
    try:
        return json.loads(text or "")
    except json.JSONDecodeError:
        return None


def _extract_org_display_fields(result: Any, target_org: str, login_hint: str) -> tuple[str, str]:
    instance_url = result.get("instanceUrl") if isinstance(result, dict) else None
    username = result.get("username") if isinstance(result, dict) else None
    if not isinstance(instance_url, str) or not instance_url or not isinstance(username, str) or not username:
        raise SalesforceServiceError(
            ERROR_AUTH_FAILED,
            f"sf CLI session for org {target_org!r} is incomplete — {login_hint}",
        )
    return instance_url, username


def _require_pinned_host(instance_url: str, pinned_host: str) -> None:
    # The invariant guard: never talk to an org other than the registered one,
    # no matter what the local CLI alias cache resolves to.
    try:
        host = (urlparse(instance_url).hostname or "").lower()
    except ValueError:
        # urlparse quotes the netloc in its message; the CLI's value is never echoed.
        raise SalesforceServiceError(ERROR_NOT_CONFIGURED, "sf CLI org display returned an instanceUrl that is not a valid URL — refusing to connect. Re-run: sf org login web.") from None
    expected = pinned_host.strip().lower()
    if host != expected:
        raise SalesforceServiceError(
            ERROR_NOT_CONFIGURED,
            (f"sf CLI org resolves to instance host {host!r}, which does not match the registered instance_host {expected!r} — refusing to connect. Fix the CLI alias or the salesforce_org entry."),
        )


@contextmanager
def _json_body_file(body: dict[str, Any] | str | bytes | None) -> Generator[str | None]:
    """Write `body` to a tempfile as JSON for the call, then clean it up.

    File-based (never a shell-joined argv string) so arbitrary field values —
    quotes, braces, unicode — round-trip exactly via `json.dump`/`json.load`,
    with no custom quoting grammar to get wrong. A ``bytes`` body (a
    multipart Metadata deploy package) is written unchanged; the CLI reads
    ``--body @file`` as raw bytes.
    """
    if body is None:
        yield None
        return
    fd, path = tempfile.mkstemp(suffix=".json", prefix="salesforce_plugin_body_")
    try:
        text = body if isinstance(body, (str, bytes)) else json.dumps(body)
        with os.fdopen(fd, "wb") as handle:
            handle.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        yield path
    finally:
        os.unlink(path)
