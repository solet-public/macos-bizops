"""The preflight checks of a cutover, without a platform-bound plugin instance."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import cast

from macos_self_deployment_plugin.preflight_probe_runner import ProbeOutcome, run_preflight_probe
from macos_self_deployment_plugin.release_manager import CandidatePaths
from macos_self_deployment_plugin.schema_preflight import (
    KIND_CANDIDATE_SNAPSHOT_MISSING,
    KIND_CURRENT_SNAPSHOT_UNRESOLVED,
    PreflightVerdict,
    SchemaChange,
    SchemaSnapshot,
    classify_snapshot_diff,
)


def run_cutover_preflight_probe(
    *,
    candidate: CandidatePaths,
    app_home: Path,
    solet_name: str,
    runtime_dir: Path,
    timeout_seconds: float,
    logger: logging.Logger,
) -> ProbeOutcome:
    """Run the shared fresh-source probe without a platform-bound plugin instance."""
    log_path = app_home / "data" / "logs" / f"preflight_probe_{uuid.uuid4().hex[:8]}.log"
    return run_preflight_probe(
        candidate=candidate,
        app_home=app_home,
        solet_name=solet_name,
        cwd=runtime_dir,
        log_path=log_path,
        timeout_seconds=timeout_seconds,
        logger=logger,
    )


def classify_cutover_schema_preflight(
    candidate: CandidatePaths,
    *,
    current_snapshot: dict[str, object] | None,
    current_release_exists: bool,
    logger: logging.Logger,
) -> PreflightVerdict:
    """Classify the shared candidate/current schema gate without platform state.

    The service plugin and the refreshed target-local adapter must use this
    same fail-closed decision; neither may grow a parallel schema policy.
    """
    cand_snapshot = candidate.schema_snapshot
    if cand_snapshot is None:
        if not current_release_exists:
            logger.info(
                "§3 schema preflight: candidate %s has no snapshot and no current release exists (first/seed deploy); allowing as baseline.",
                candidate.release_id,
            )
            return PreflightVerdict(is_additive=True, breaking_changes=())
        logger.error(
            "§3 schema preflight FAIL-CLOSED: candidate %s carries no snapshot but a current release exists (producer failed); refusing the deploy — cannot certify the change rollback-safe.",
            candidate.release_id,
        )
        return PreflightVerdict(
            is_additive=False,
            breaking_changes=(
                SchemaChange(
                    kind=KIND_CANDIDATE_SNAPSHOT_MISSING,
                    namespace="",
                    table=None,
                    column=None,
                    detail=("candidate has no declared-schema snapshot in steady state (producer failed) — fail-closed"),
                ),
            ),
        )
    if current_snapshot is None:
        if not current_release_exists:
            logger.info(
                "§3 schema preflight: candidate %s has a snapshot but no current release exists (true bootstrap); allowing as baseline.",
                candidate.release_id,
            )
            return PreflightVerdict(is_additive=True, breaking_changes=())
        logger.error(
            "§3 schema preflight FAIL-CLOSED: candidate %s has a snapshot and a current release exists, but the current snapshot is unresolved (the baseline derive returned None instead of a snapshot or a raise); refusing the deploy.",
            candidate.release_id,
        )
        return PreflightVerdict(
            is_additive=False,
            breaking_changes=(
                SchemaChange(
                    kind=KIND_CURRENT_SNAPSHOT_UNRESOLVED,
                    namespace="",
                    table=None,
                    column=None,
                    detail=("current release exists but its schema snapshot is unresolved (derive returned None) — fail-closed"),
                ),
            ),
        )
    verdict = classify_snapshot_diff(
        cast("SchemaSnapshot", current_snapshot),
        cast("SchemaSnapshot", cand_snapshot),
    )
    log = logger.info if verdict.is_additive else logger.error
    log("§3 schema preflight: %s", verdict.summary())
    return verdict
