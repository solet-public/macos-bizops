"""Attestation of the code that the running copy serves."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from macos_self_deployment_plugin import process_identity
from macos_self_deployment_plugin.constants import ENV_SOLET_COLOR, ENV_SOLET_INSTANCE_ID, ENV_SOLET_NAME, ENV_SOLET_RELEASE_ID
from macos_self_deployment_plugin.release_access import ReleaseAccess
from macos_self_deployment_plugin.self_runtime import SelfRuntime
from macos_self_deployment_plugin.surface_digest import reconciliation_surface_digest, release_surface_digest


@dataclass(frozen=True, slots=True)
class _RuntimeAttestationContext:
    """Immutable facts read once while constructing a runtime attestation."""

    release_id: str
    code_root: Path
    current_release_id: str
    active_instance_id: str
    active_color: str
    self_instance_id: str
    self_color: str
    version_raw: bytes
    version: dict[str, Any]


class RuntimeAttestation:
    """Proof of which immutable release this process runs."""

    def __init__(self, runtime: SelfRuntime, releases: ReleaseAccess) -> None:
        self._runtime = runtime
        self._releases = releases

    def attest_runtime_code(
        self,
        *,
        reconciliation_id: str,
        verification_modules: tuple[str, ...],
    ) -> dict[str, Any]:
        """Return a read-only attestation of this process's immutable release.

        Requested modules are observed only in ``sys.modules``.  In
        particular, this method never imports a module merely to make a
        reconciliation proof pass.
        """
        self._validate_verification_modules(verification_modules)
        context = self._runtime_attestation_context()
        return self._runtime_attestation_payload(
            reconciliation_id,
            verification_modules,
            context,
        )

    @staticmethod
    def _validate_verification_modules(verification_modules: tuple[str, ...]) -> None:
        if len(set(verification_modules)) != len(verification_modules):
            raise ValueError("verification_modules must not contain duplicates")
        if any(not module or not module.replace(".", "").isidentifier() for module in verification_modules):
            raise ValueError("verification_modules must contain qualified Python module names")

    def _runtime_attestation_context(self) -> _RuntimeAttestationContext:
        release_id = self._attestation_release_id()
        manager = self._releases.get_release_manager()
        code_root = (manager.releases_root / release_id / "code").resolve(strict=True)
        router_status = self._runtime.require_client().status()
        version_path = manager.releases_root / release_id / "VERSION"
        version_raw = version_path.read_bytes()
        version = json.loads(version_raw)
        if not isinstance(version, dict):
            raise RuntimeError(f"release VERSION must be an object: {version_path}")
        return _RuntimeAttestationContext(
            release_id=release_id,
            code_root=code_root,
            current_release_id=manager.current_release or "",
            active_instance_id=str(router_status.get("active_instance_id") or ""),
            active_color=str(router_status.get("active_color") or ""),
            self_instance_id=self._runtime.instance_id or os.environ.get(ENV_SOLET_INSTANCE_ID, ""),
            self_color=self._runtime.color or os.environ.get(ENV_SOLET_COLOR, ""),
            version_raw=version_raw,
            version=version,
        )

    @staticmethod
    def _attestation_release_id() -> str:
        release_id = os.environ.get(ENV_SOLET_RELEASE_ID, "")
        if not release_id:
            raise RuntimeError(f"{ENV_SOLET_RELEASE_ID} is required for runtime attestation")
        return release_id

    def _runtime_attestation_payload(
        self,
        reconciliation_id: str,
        verification_modules: tuple[str, ...],
        context: _RuntimeAttestationContext,
    ) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "status": "attested",
            "solet_name": self._runtime.solet_name or os.environ.get(ENV_SOLET_NAME, ""),
            "served_by_self": (context.active_instance_id == context.self_instance_id and context.active_color == context.self_color),
            "self_instance_id": context.self_instance_id,
            "self_color": context.self_color,
            "self_pid": os.getpid(),
            "self_start_token": process_identity.start_token(os.getpid()) or "",
            "router_active_instance_id": context.active_instance_id,
            "router_active_color": context.active_color,
            "release_id": context.release_id,
            "current_release_id": context.current_release_id,
            "manifest_etag": str(context.version.get("manifest_etag") or ""),
            "reconciliation_id": reconciliation_id,
            "source_surface_sha256": reconciliation_surface_digest(context.code_root),
            "release_surface_sha256": release_surface_digest(context.code_root),
            "release_version_sha256": f"sha256:{hashlib.sha256(context.version_raw).hexdigest()}",
            "modules": [self._module_attestation(name, context.code_root) for name in verification_modules],
            "sample_basis": "verification_modules_full",
        }

    @staticmethod
    def _module_attestation(name: str, code_root: Path) -> dict[str, Any]:
        module = sys.modules.get(name)
        if module is None:
            return {"name": name, "loaded": False, "origin_realpath": "", "content_sha256": ""}
        raw_origin = getattr(module, "__file__", None)
        if not isinstance(raw_origin, str) or not raw_origin:
            return {"name": name, "loaded": True, "origin_realpath": "", "content_sha256": ""}
        origin = Path(raw_origin).resolve(strict=True)
        if not origin.is_relative_to(code_root) or not origin.is_file():
            return {"name": name, "loaded": True, "origin_realpath": str(origin), "content_sha256": ""}
        digest = hashlib.sha256(origin.read_bytes()).hexdigest()
        return {
            "name": name,
            "loaded": True,
            "origin_realpath": str(origin),
            "content_sha256": f"sha256:{digest}",
        }
