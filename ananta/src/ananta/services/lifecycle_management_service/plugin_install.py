"""Install an editable plugin and unwind a partial install."""

import importlib
import importlib.metadata
import logging
import site
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import yaml

from ananta.core.domain.enums import ActionStatus
from ananta.core.plugins.plugin_installer import (
    PluginInstallError,
)
from ananta.services.lifecycle_management_service.lifecycle_results import error_result
from ananta.services.lifecycle_management_service.plugin_runtime import PluginRuntime

_PLUGIN_INSTALL_MARKERS: tuple[str, ...] = ("plugin.yaml", "pyproject.toml")


logger = logging.getLogger(__name__)


class PluginInstall:
    """Install an editable plugin and unwind a partial install."""

    def __init__(self, runtime: PluginRuntime) -> None:
        self._runtime = runtime

    def install_plugin_from_path(self, path: str) -> dict[str, Any]:
        """Install a plugin from a local source directory at runtime.

        Stage-then-atomic-commit via ``plugin_manager.installer``: pip-install
        the artifact, then discover → instantiate → contract-validate → wire
        the new plugin OFF to the side and commit it with a single atomic
        roster insert. Any failure after a successful pip install rolls the
        pip artifact back and leaves the live roster, allowlist, and every
        pre-existing plugin instance byte-identical (the C1 atomicity
        contract). A failed install can no longer clear-and-rebuild the roster
        and zombify every live plugin.

        Caller-serialization assumption (unchanged, but shrunk): the platform
        action processor sequences verb calls; the only remaining read-modify-
        write on shared state is the installer's allowlist add, and the commit
        itself is a single dict store safe against concurrent roster readers.
        """
        try:
            resolved = self._validate_install_source(path)
            if isinstance(resolved, dict):
                return resolved
            source, new_plugin_name = resolved

            plugin_manager = self._runtime.require_plugin_manager()
            if isinstance(plugin_manager, dict):
                return plugin_manager

            # Pre-pip fail-closed guard: pip must NOT run for a name that
            # already exists in this environment. Otherwise a later staged /
            # wiring / strict-refresh failure hits the rollback
            # `pip uninstall <name>`, which removes the PRE-EXISTING
            # distribution by name — and there is no way to restore it, so the
            # failed install is not byte-identical (the g_suite / connector
            # incident shape). Guard on BOTH the live roster (loaded) AND the
            # installed entry-point set (an installed-but-NOT-loaded plugin —
            # e.g. an inert connector awaiting a blue-green boot — is absent
            # from the roster but present in importlib.metadata). Route to
            # apply_manifest without touching pip. (Full Q1 deprecation —
            # dead-branch deletion + KB rewrite — is C1b.)
            if new_plugin_name in plugin_manager.plugins:
                return error_result(f"plugin {new_plugin_name!r} is already loaded; runtime re-install cannot replace a live instance — use apply_manifest (blue-green) for code pickup")
            if new_plugin_name in self._installed_plugin_entry_point_names():
                return error_result(f"plugin {new_plugin_name!r} is already installed in this environment (entry-point present) but not loaded; runtime install cannot safely replace an existing distribution — use apply_manifest (blue-green) to activate it")

            try:
                self._run_pip_install_editable(source)
            except Exception as exc:
                # pip failed → there is no artifact to roll back. (Hardening
                # the pip boundary into a dedicated import_plugin verb is
                # tracked separately; this keeps the failure honest today.)
                logger.error(
                    f"pip install for plugin from path {path!r} failed: {exc}",
                    exc_info=True,
                )
                return error_result(f"Failed to install plugin from path {path!r}: pip install failed: {exc}")

            return self._stage_commit_or_rollback(
                plugin_manager,
                source,
                new_plugin_name,
                path,
            )

        except Exception as e:
            logger.error(
                f"Error installing plugin from path {path!r}: {e}",
                exc_info=True,
            )
            return error_result(f"Failed to install plugin from path {path!r}: {e}")

    def _stage_commit_or_rollback(
        self,
        plugin_manager: Any,
        source: Path,
        new_plugin_name: str,
        path: str,
    ) -> dict[str, Any]:
        """Post-pip: cache-invalidate → staged atomic install → registry refresh.

        Any failure after the successful pip install rolls the pip artifact
        back and returns an error envelope, so the live roster is never left
        mutated by a failed install. A ``PluginInstallError`` from the staged
        install names the failing phase; a post-commit registry-refresh
        failure unwinds the committed install atomically.
        """
        try:
            self._invalidate_importlib_caches()
            plugin = plugin_manager.installer.install(
                new_plugin_name,
                wire=lambda p: self._runtime.wire_plugin_instance(plugin_manager, p),
            )
        except PluginInstallError as exc:
            self._pip_uninstall_safe(new_plugin_name)
            return error_result(f"Failed to install plugin from path {path!r} at phase {exc.phase}: {exc}; pip artifact rolled back")
        except Exception as exc:
            # cache-invalidation (or any other post-pip failure): roll the pip
            # artifact back so a later launch does not pick up a half-install.
            self._pip_uninstall_safe(new_plugin_name)
            return error_result(f"Failed to install plugin from path {path!r}: {exc}; pip artifact rolled back")

        try:
            # Collect keys INSIDE the try (RIDER-2): a get_available_actions
            # raise on the committed instance must also unwind, not escape to
            # the outer catch-all leaving the install committed-but-unwound.
            new_process_keys = self._runtime.collect_plugin_process_keys(plugin)
            self._runtime.refresh_registry_for_plugin(new_plugin_name, strict=True)
        except Exception as exc:
            teardown_detail = self._unwind_committed_install(
                plugin_manager,
                new_plugin_name,
            )
            if teardown_detail is None:
                return error_result(f"install of {new_plugin_name!r} rolled back: registry refresh failed: {exc}")
            # Roster + allowlist ARE clean (robust remove), but stop/de-register
            # was partial — report honestly instead of a definitive rollback.
            return error_result(f"install of {new_plugin_name!r} FAILED (registry refresh failed: {exc}) and rollback was PARTIAL: {teardown_detail}; a restart is recommended to clear residual state")
        return self._install_success_envelope(
            new_plugin_name,
            source,
            new_process_keys,
        )

    def _installed_plugin_entry_point_names(self) -> set[str]:
        """Names of ``ananta.plugins`` entry points currently installed in this venv.

        Invalidates the metadata cache first so the pre-pip guard sees the true
        on-disk install state (a plugin installed by a prior operation or
        another session into the shared venv), not a stale snapshot — a
        false-negative here would let pip run and a later rollback uninstall the
        pre-existing distribution.
        """
        importlib.metadata.MetadataPathFinder.invalidate_caches()
        return {ep.name for ep in importlib.metadata.entry_points().select(group="ananta.plugins")}

    def _validate_install_source(
        self,
        path: str,
    ) -> tuple[Path, str] | dict[str, Any]:
        """Validate the install path + resolve the new plugin's name.

        Returns the resolved ``(source, plugin_name)`` pair on success, or
        an error envelope on any precondition violation (empty path,
        non-directory, missing install marker, unresolvable plugin name).
        """
        if not path:
            return error_result("path is required")
        source = Path(path).expanduser().resolve()
        if not source.exists() or not source.is_dir():
            return error_result(f"path {source} does not exist or is not a directory")
        if not any((source / marker).exists() for marker in _PLUGIN_INSTALL_MARKERS):
            return error_result(f"path {source} does not contain any of {_PLUGIN_INSTALL_MARKERS}; refusing to install")
        new_plugin_name = self._resolve_plugin_name_from_source(source)
        if not new_plugin_name:
            return error_result(f'could not resolve plugin entry-point name from pyproject.toml [project.entry-points."ananta.plugins"] or plugin.yaml at {source}')
        return source, new_plugin_name

    def _install_success_envelope(
        self,
        plugin_name: str,
        source: Path,
        process_keys: list[str],
    ) -> dict[str, Any]:
        """Build the canonical ``install_plugin_from_path`` success envelope."""
        return {
            "action_status": ActionStatus.COMPLETED.value,
            "data": {
                "installed": True,
                "plugin_name": plugin_name,
                "new_process_keys": process_keys,
                "message": (f"Installed plugin '{plugin_name}' from {source}; {len(process_keys)} process key(s) registered"),
            },
            "actions": [],
        }

    def _run_pip_install_editable(self, source: Path) -> None:
        """Run ``pip install -e <source>`` against the active interpreter."""
        completed = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-e", str(source)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(f"pip install -e {source} failed (exit {completed.returncode}): {completed.stderr.strip() or completed.stdout.strip()}")
        logger.info("Installed plugin source %s via pip install -e", source)

    def _invalidate_importlib_caches(self) -> None:
        """Reset import + metadata caches AND refresh sys.path after pip install.

        Three things have to happen for the new plugin to be reachable
        in-session after ``pip install -e <source>``:

        1. ``importlib.invalidate_caches()`` — drop the finder-side cache
           so newly-written ``.dist-info/`` directories become visible.
        2. ``importlib.metadata.MetadataPathFinder.invalidate_caches()`` —
           drop the metadata-side ``EntryPoints`` snapshot so
           ``entry_points(group="ananta.plugins")`` re-reads the
           filesystem (ER-12 Bug-B).
        3. ``site.addsitedir`` for each site-packages directory — process
           the newly-written editable ``.pth`` files so the source
           directory lands on ``sys.path``. Without this step the entry
           point's metadata is visible but ``import_module`` raises
           ``ModuleNotFoundError`` because the running interpreter's
           ``sys.path`` still reflects startup state. The design memo
           §5 (i) missed this layer; the F3 smoke surfaced it
           empirically (PEP 660 editable installs ship a startup-time
           ``.pth`` that ``invalidate_caches`` does not touch).

        ``addsitedir`` is idempotent against ``sys.path`` (CPython's
        internal ``known_paths`` set prevents duplicate appends) but does
        re-process every ``.pth`` file under each site-packages directory
        on each call — O(N·M) work bounded by typical solet size
        (~3 site-packages dirs × ~50 .pth files). ``sys.path`` mutation
        is not thread-safe; callers must serialize ``install_plugin_from_path``
        invocations (the platform action processor does so today).
        """
        importlib.invalidate_caches()
        importlib.metadata.MetadataPathFinder.invalidate_caches()
        for path in site.getsitepackages():
            site.addsitedir(path)

    def _resolve_plugin_name_from_source(self, source: Path) -> str:
        """Parse the plugin's entry-point name from its source directory.

        Prefers ``pyproject.toml``'s
        ``[project.entry-points."ananta.plugins"]`` block — the lone key
        there is what :class:`PluginDiscovery` matches against. Falls
        back to ``plugin.yaml``'s ``name`` field when pyproject does not
        carry an entry-points block. Returns the empty string when
        neither is resolvable; the caller treats that as a fail-closed
        precondition violation.

        For pyproject sources with multiple ``ananta.plugins`` entries,
        returns the FIRST entry by insertion order. the solet-tree plugins are
        single-entry by convention today (grep across
        ``plugins/*/pyproject.toml``); this resolver does not support
        multi-entry pyprojects.
        """
        pyproject = source / "pyproject.toml"
        if pyproject.is_file():
            with pyproject.open("rb") as fh:
                data = tomllib.load(fh)
            entry_points = (data.get("project") or {}).get("entry-points", {}).get("ananta.plugins", {})
            if isinstance(entry_points, dict) and entry_points:
                return next(iter(entry_points))

        plugin_yaml = source / "plugin.yaml"
        if plugin_yaml.is_file():
            doc = yaml.safe_load(plugin_yaml.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                name = doc.get("name", "")
                if isinstance(name, str) and name:
                    return name
        return ""

    def _unwind_committed_install(
        self,
        plugin_manager: Any,
        plugin_name: str,
    ) -> str | None:
        """Roll back a committed install; return None if fully clean, else a detail.

        Used when a POST-commit step (registry refresh) fails: remove the
        plugin from the roster + allowlist via the symmetric
        ``installer.remove`` and roll the pip artifact back — preserving the C1
        contract (error envelope ⇒ platform as-before). ``installer.remove``
        ALWAYS clears the roster + allowlist (best-effort stop + de-register),
        so the pip rollback below can never strand a roster entry on an
        uninstalled distribution. A raise from ``remove`` means the roster IS
        clean but stop/de-register was partial — returned as a detail string so
        the caller reports the partial teardown honestly rather than claiming a
        definitive rollback. The registry is NOT re-refreshed (nothing was
        registered — the refresh is what failed); the de-register prunes any
        partial registry-dict entry idempotently (registry dict only; see
        ``_deregister_process_keys`` — discovery vectors are not pruned, and in
        the unwind path nothing was ever registered anyway).
        """
        teardown_detail: str | None = None
        try:
            plugin_manager.installer.remove(
                plugin_name,
                stop=lambda p: self._runtime.stop_lifecycle_plugin_if_running(
                    p,
                    plugin_name,
                ),
                deregister=self._runtime.deregister_process_keys,
            )
        except Exception as exc:
            teardown_detail = str(exc)
            logger.warning(
                "partial unwind of committed install %r: %s",
                plugin_name,
                exc,
            )
        self._pip_uninstall_safe(plugin_name)
        return teardown_detail

    def _pip_uninstall_safe(self, plugin_name: str) -> None:
        """Roll back a pip install on post-pip validation failure (ER-6).

        Used by ``install_plugin_from_path`` when pip succeeded but the
        plugin failed contract validation during discovery. Subprocess
        failures here are logged but do NOT mask the caller's original
        validation error envelope.

        Pairs the uninstall with a cache invalidation so subsequent
        ``importlib.metadata.entry_points`` calls do not see the
        rolled-back plugin. Without this, the rollback is observable on
        disk but invisible at the metadata layer until the next
        unrelated install or process restart.
        """
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "pip", "uninstall", "--yes", plugin_name],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            logger.warning(
                "pip uninstall %s rollback failed to launch: %s",
                plugin_name,
                exc,
            )
            return
        if completed.returncode != 0:
            logger.warning(
                "pip uninstall %s rollback exited %d: %s",
                plugin_name,
                completed.returncode,
                completed.stderr.strip() or completed.stdout.strip(),
            )
        self._invalidate_importlib_caches()
