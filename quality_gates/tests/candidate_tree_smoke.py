"""Focused production-path smoke for exact candidate-tree construction."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from importlib import import_module
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any, cast
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

from quality_gates import candidate_tree  # noqa: E402
from quality_gates.tests.candidate_repo_smoke import (  # noqa: E402
    _build_fixture_repo,
    _foreign_repo,
    _git_snapshot,
    _hostile_git_cases,
)
from quality_gates.tests.candidate_repo_smoke import (  # noqa: E402
    _fixture_env as _safe_env,
)

identity_gate = import_module("quality_gates.macos_" + "bizops_identity_gate")
_RETIRED = "biz" + "ops" + "_standard"


def _base_files() -> dict[str, bytes]:
    return {
        "delete.txt": b"base deletion sentinel\n",
        "old.txt": b"base rename sentinel\n",
        "stable.txt": b"stable base bytes\n",
        "tracked-outside.txt": b"clean committed bytes\n",
    }


def _write(root: Path, relpath: str, content: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@contextmanager
def _mock_base(files: dict[str, bytes], modes: dict[str, str] | None = None) -> Generator[None]:
    recorded_modes = modes or {}
    blobs = tuple(
        candidate_tree._GitBlob(
            path=path,
            object_id=f"{index:040x}",
            mode=recorded_modes.get(path, "100644"),
        )
        for index, path in enumerate(sorted(files), start=1)
    )
    contents = {blob.object_id: files[blob.path] for blob in blobs}
    with (
        patch.object(candidate_tree, "_git_tree_blobs", return_value=blobs),
        patch.object(candidate_tree, "_git_blob_contents", return_value=contents),
    ):
        yield


def _fixture_env() -> dict[str, str]:
    """Drop inherited Git selectors from disposable fixture subprocesses."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ("git", *arguments),
        cwd=root,
        env=_fixture_env(),
        check=True,
        capture_output=True,
    )


@contextmanager
def _combined_candidate(root: Path) -> Generator[candidate_tree.CandidateTree]:
    _write(root, "added.txt", f'bundle = "{_RETIRED}"\n')
    _write(root, "new.txt", f'profile = "{_RETIRED}"\n')
    _write(root, "tracked-outside.txt", f'bundle = "{_RETIRED}"\n')
    _write(root, "untracked-outside.txt", f'bundle = "{_RETIRED}"\n')
    scope = ("added.txt", "delete.txt", "old.txt", "new.txt")
    with _mock_base(_base_files()):
        with candidate_tree.build_candidate_tree(
            root,
            scope,
            renames=(candidate_tree.Rename(old="old.txt", new="new.txt"),),
        ) as candidate:
            yield candidate


def _assert_overlay_shape(candidate: candidate_tree.CandidateTree) -> None:
    assert "added.txt" in candidate.paths
    assert "delete.txt" not in candidate.paths
    assert "old.txt" not in candidate.paths
    assert "new.txt" in candidate.paths
    assert (candidate.root / "tracked-outside.txt").read_bytes() == (b"clean committed bytes\n")
    assert not (candidate.root / "untracked-outside.txt").exists()
    assert candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest) == candidate.paths


def _assert_scanner_isolation(candidate: candidate_tree.CandidateTree) -> None:
    occurrences = identity_gate.scan_paths(candidate.root, candidate.paths)
    blocked_paths = {item.path for item in occurrences if item.classification is None}
    assert blocked_paths == {"added.txt", "new.txt"}, blocked_paths


def _check_overlay_and_isolation() -> int:
    with TemporaryDirectory() as temporary:
        with _combined_candidate(Path(temporary)) as candidate:
            _assert_overlay_shape(candidate)
            _assert_scanner_isolation(candidate)
    return 8


def _check_explicit_manifest_evaluation() -> int:
    with TemporaryDirectory() as temporary:
        with _combined_candidate(Path(temporary)) as candidate:
            with (
                patch.object(identity_gate, "_live_contract_violations", return_value=[]),
                patch.object(identity_gate, "_HISTORICAL_LINE_ANCHORS", frozenset()),
                patch.object(identity_gate, "_NEGATIVE_LINE_ANCHORS", frozenset()),
                patch.object(
                    identity_gate,
                    "_DETECTOR_DEFINITION_LINE_ANCHORS",
                    frozenset(),
                ),
            ):
                occurrences, violations = identity_gate.evaluate_repository(
                    candidate.root,
                    candidate_manifest=candidate.manifest,
                )
            assert {item.path for item in occurrences} == {"added.txt", "new.txt"}
            assert len(violations) == 2
    return 2


def _check_censusable_manifest_excludes_symlinks() -> int:
    """A faithful candidate lists symlinks; a content census cannot read them.

    This is the crash the fidelity repair exposed: while candidates flattened
    symlinks into ordinary files, every manifest entry was readable, so the
    scanner's fail-closed check never met one. The complete manifest keeps the
    symlink (acquisition integrity); only the reading view drops it.

    Discriminators: drop the filter and the third assertion reds with the exact
    census crash; drop the scanner's fail-closed raise and the fourth reds.
    """
    with TemporaryDirectory() as temporary:
        root = Path(temporary) / "snapshot"
        (root / "inner").mkdir(parents=True)
        (root / "inner" / "file.txt").write_text("plain\n", encoding="utf-8")
        (root / "regular.txt").write_text("plain\n", encoding="utf-8")
        (root / "link_dir").symlink_to(Path("inner"))
        (root / "link_file.txt").symlink_to(Path("regular.txt"))

        listed = candidate_tree._snapshot_paths(root)
        manifest = Path(temporary) / "manifest.txt"
        manifest.write_bytes(candidate_tree._manifest_bytes(listed))

        assert set(listed) >= {"link_dir", "link_file.txt"}, listed
        assert candidate_tree.validate_candidate_manifest(root, manifest) == listed

        censusable = candidate_tree.censusable_manifest_paths(root, manifest)
        assert set(censusable) == {"inner/file.txt", "regular.txt"}, censusable

        identity_gate.scan_paths(root, censusable)

        try:
            identity_gate.scan_paths(root, listed)
        except RuntimeError as exc:
            assert "absent or non-regular" in str(exc), exc
        else:
            raise AssertionError("the scanner must still fail closed on a symlink")
    return 5


def _check_manifest_fail_closed() -> int:
    with TemporaryDirectory() as temporary:
        with _combined_candidate(Path(temporary)) as candidate:
            candidate.manifest.write_text("added.txt\n", encoding="utf-8")
            try:
                candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest)
            except candidate_tree.CandidateManifestError as exc:
                assert "incomplete" in str(exc)
            else:
                raise AssertionError("an incomplete candidate manifest must fail closed")
            candidate.manifest.write_text("added.txt\nadded.txt\n", encoding="utf-8")
            try:
                candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest)
            except candidate_tree.CandidateManifestError as exc:
                assert "duplicates" in str(exc)
            else:
                raise AssertionError("a duplicate candidate manifest must fail closed")
    return 2


def _assert_git_pointer_refused(candidate: candidate_tree.CandidateTree, relpath: str, place: str) -> None:
    pointer = candidate.root / relpath
    pointer.parent.mkdir(parents=True, exist_ok=True)
    if place == "symlink":
        pointer.symlink_to("/nonexistent-shared-git-dir")
    else:
        pointer.write_text("gitdir: /shared/checkout/.git/worktrees/lane\n", encoding="utf-8")
    try:
        candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest)
    except candidate_tree.CandidateManifestError as exc:
        assert "a .git pointer file" in str(exc) and relpath in str(exc), str(exc)
    else:
        raise AssertionError(f"a hand-placed {place} .git pointer at {relpath} must be refused")
    pointer.unlink()
    assert candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest) == candidate.paths


def _check_git_pointer_file_refused() -> int:
    """iss_97f1764b: a `.git` pointer FILE anywhere in a candidate tree is refused, while the private `.git` directory is not."""
    with TemporaryDirectory() as temporary:
        with _combined_candidate(Path(temporary)) as candidate:
            private = candidate.root / ".git"
            private.mkdir()
            (private / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            assert candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest) == candidate.paths
            private_file = private / "HEAD"
            private_file.unlink()
            private.rmdir()
            _assert_git_pointer_refused(candidate, ".git", "file")
            _assert_git_pointer_refused(candidate, "nested/dir/.git", "file")
            _assert_git_pointer_refused(candidate, ".git", "symlink")
    return 7


def _expect_path_failure(root: Path, scope: tuple[str, ...]) -> None:
    with _mock_base(_base_files()):
        try:
            with candidate_tree.build_candidate_tree(root, scope):
                pass
        except candidate_tree.CandidateTreeError:
            return
    raise AssertionError(f"invalid scope unexpectedly succeeded: {scope}")


def _check_invalid_inputs() -> int:
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _write(root, "directory/child.txt", "ordinary\n")
        for scope in (
            ("/absolute.txt",),
            ("../traversal.txt",),
            ("stable.txt", "stable.txt"),
            ("directory",),
            ("missing-everywhere.txt",),
        ):
            _expect_path_failure(root, scope)
        with _mock_base(_base_files()):
            try:
                with candidate_tree.build_candidate_tree(
                    root,
                    ("old.txt", "new.txt"),
                    renames=(candidate_tree.Rename(old="old.txt", new="new.txt"),),
                ):
                    pass
            except candidate_tree.CandidateOverlayError as exc:
                assert "new path is absent" in str(exc)
            else:
                raise AssertionError("an unresolved rename must fail closed")
        try:
            candidate_tree._git_tree_blobs(root, "missing-base-object")
        except candidate_tree.CandidateGitError:
            pass
        else:
            raise AssertionError("a missing base object must fail closed")
    return 8


def _check_raw_git_tree_bytes() -> int:
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _git(root, "init", "-q")
        _write(
            root,
            ".gitattributes",
            "ignored.txt export-ignore\nsubst.txt export-subst\n",
        )
        _write(root, "ignored.txt", "must remain in the raw candidate\n")
        _write(root, "subst.txt", "$Format:%H$\n")
        _git(root, "add", ".gitattributes", "ignored.txt", "subst.txt")
        _git(
            root,
            "-c",
            "user.name=Candidate Smoke",
            "-c",
            "user.email=candidate@example.invalid",
            "commit",
            "-qm",
            "base",
        )
        _write(root, "overlay.txt", "ordinary overlay\n")
        with candidate_tree.build_candidate_tree(root, ("overlay.txt",)) as candidate:
            assert "ignored.txt" in candidate.paths
            assert (candidate.root / "ignored.txt").read_text(encoding="utf-8") == ("must remain in the raw candidate\n")
            assert (candidate.root / "subst.txt").read_text(encoding="utf-8") == ("$Format:%H$\n")
    return 3


def _check_portable_path_integrity() -> int:
    collisions = (
        ("Case.txt", "case.txt"),
        ("caf\N{LATIN SMALL LETTER E WITH ACUTE}.txt", "cafe\N{COMBINING ACUTE ACCENT}.txt"),
    )
    for paths in collisions:
        try:
            candidate_tree._assert_portable_path_set(paths, source="fixture")
        except candidate_tree.CandidateGitError as exc:
            assert "collision" in str(exc)
        else:
            raise AssertionError(f"portable collision was accepted: {paths}")
    try:
        candidate_tree._assert_snapshot_matches(
            ("expected.txt", "omitted.txt"),
            ("expected.txt",),
            source="fixture",
        )
    except candidate_tree.CandidateManifestError as exc:
        assert "omitted.txt" in str(exc)
    else:
        raise AssertionError("an expected-path omission must fail closed")
    return 3


def _check_path_type_transitions() -> int:
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _write(root, "node", "replacement file\n")
        with _mock_base({"node/child.txt": b"base child\n"}):
            with candidate_tree.build_candidate_tree(root, ("node", "node/child.txt")) as candidate:
                assert candidate.paths == ("node",)
                assert (candidate.root / "node").read_bytes() == b"replacement file\n"
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _write(root, "node/child.txt", "replacement child\n")
        with _mock_base({"node": b"base file\n"}):
            with candidate_tree.build_candidate_tree(root, ("node", "node/child.txt")) as candidate:
                assert candidate.paths == ("node/child.txt",)
                assert (candidate.root / "node/child.txt").read_bytes() == (b"replacement child\n")
    return 4


def _check_mode_fidelity() -> int:
    """A candidate that drops modes can host static gates only (CTF-01)."""

    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _write(root, "overlay.txt", "overlay bytes\n")
        _write(root, "overlay-exec.sh", "#!/bin/sh\necho overlay\n")
        (root / "overlay-exec.sh").chmod(0o755)
        base = {
            "pkg/real.txt": b"reached through the link\n",
            "link": b"pkg",
            "scripts/run.sh": b"#!/bin/sh\necho base\n",
            "plain.txt": b"plain\n",
        }
        modes = {"link": "120000", "scripts/run.sh": "100755"}
        with _mock_base(base, modes):
            with candidate_tree.build_candidate_tree(root, ("overlay.txt", "overlay-exec.sh")) as candidate:
                _assert_exec_bits_survive(candidate)
                _assert_symlink_survives(candidate)
                _assert_census_excludes_exhaust(candidate)

    return 10


def _assert_exec_bits_survive(candidate: candidate_tree.CandidateTree) -> None:
    script = candidate.root / "scripts/run.sh"
    assert script.stat().st_mode & 0o111 == 0o111, oct(script.stat().st_mode)
    assert os.access(script, os.X_OK)
    assert (candidate.root / "plain.txt").stat().st_mode & 0o111 == 0
    overlay_exec = candidate.root / "overlay-exec.sh"
    assert overlay_exec.stat().st_mode & 0o111 == 0o111
    assert (candidate.root / "overlay.txt").stat().st_mode & 0o111 == 0


def _assert_symlink_survives(candidate: candidate_tree.CandidateTree) -> None:
    link = candidate.root / "link"
    assert link.is_symlink(), "symlink blob was flattened into a regular file"
    assert os.readlink(link) == "pkg"
    assert (link / "real.txt").read_bytes() == b"reached through the link\n"
    assert "link" in candidate.paths


def _assert_census_excludes_exhaust(candidate: candidate_tree.CandidateTree) -> None:
    """A battery writes bytecode into the tree it is measuring; the census must
    stay a statement about content, not about the battery's exhaust."""

    polluted = candidate.root / "pkg/__pycache__/real.cpython-313.pyc"
    polluted.parent.mkdir(parents=True, exist_ok=True)
    polluted.write_bytes(b"\x00bytecode\n")
    revalidated = candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest)
    assert revalidated == candidate.paths, "bytecode contaminated the census"


def _check_external_aggregation_symlink() -> int:
    """A scoped sibling-repository link is faithful in both candidate modes."""

    target = "../../sibling-repo/docs"
    with TemporaryDirectory() as temporary:
        workspace = Path(temporary)
        root = workspace / "candidate"
        root.mkdir()
        (workspace / "sibling-repo" / "docs").mkdir(parents=True)
        _git(root, "init", "-q")
        _write(root, "README", "base\n")
        _git(root, "add", "README")
        _git(
            root,
            "-c",
            "user.name=Candidate Smoke",
            "-c",
            "user.email=candidate@example.invalid",
            "commit",
            "-qm",
            "base",
        )
        link = root / "knowledge_bases" / "sibling_repo"
        link.parent.mkdir()
        link.symlink_to(target)
        scope = ("knowledge_bases/sibling_repo",)

        with candidate_tree.build_candidate_tree(root, scope) as candidate:
            materialized = candidate.root / scope[0]
            assert materialized.is_symlink()
            assert os.readlink(materialized) == target
            assert scope[0] in candidate.paths

        _git(root, "add", scope[0])
        with candidate_tree.build_staged_tree(root, scope) as candidate:
            materialized = candidate.root / scope[0]
            assert materialized.is_symlink()
            assert os.readlink(materialized) == target
            assert scope[0] in candidate.paths
    return 6


def _check_tracked_generated_artifact_refused() -> int:
    """Excluding battery exhaust is only sound while no base TRACKS such a path."""

    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _write(root, "overlay.txt", "overlay bytes\n")
        with _mock_base({"quality_gates/__pycache__/gate.cpython-313.pyc": b"\x00"}):
            try:
                with candidate_tree.build_candidate_tree(root, ("overlay.txt",)):
                    raise AssertionError("a tracked generated artifact was excluded silently")
            except candidate_tree.CandidateGitError:
                pass
    return 1


def _check_staged_snapshot() -> int:
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        _git(root, "init", "-q")
        _write(root, "staged.txt", "base\n")
        _write(root, "other.txt", "other base\n")
        _git(root, "add", "staged.txt", "other.txt")
        _git(
            root,
            "-c",
            "user.name=Candidate Smoke",
            "-c",
            "user.email=candidate@example.invalid",
            "commit",
            "-qm",
            "base",
        )
        _write(root, "staged.txt", "staged bytes\n")
        _write(root, "other.txt", "unrelated staged bytes\n")
        _write(root, "outside.txt", "untracked\n")
        _git(root, "add", "staged.txt", "other.txt")
        with candidate_tree.build_staged_tree(root) as candidate:
            assert (candidate.root / "staged.txt").read_bytes() == b"staged bytes\n"
            assert not (candidate.root / "outside.txt").exists()
        with candidate_tree.build_staged_tree(root, ("staged.txt",)) as candidate:
            assert (candidate.root / "staged.txt").read_bytes() == b"staged bytes\n"
            assert (candidate.root / "other.txt").read_bytes() == b"other base\n"
    return 4


def _check_frozen_entry_composition() -> int:
    """A wave materializes frozen bytes, modes, and deletion without a source reread."""
    with TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        root.mkdir()
        _git(root, "init", "-q")
        _write(root, "delete.txt", "base delete\n")
        _write(root, "replace.txt", "base replace\n")
        _git(root, "add", "delete.txt", "replace.txt")
        _git(
            root,
            "-c",
            "user.name=Candidate Smoke",
            "-c",
            "user.email=candidate@example.invalid",
            "commit",
            "-qm",
            "base",
        )
        destination = (Path(temporary) / "frozen").resolve()
        tree = candidate_tree.materialize_frozen_entries(
            root,
            destination,
            (
                candidate_tree.FrozenEntry("delete.txt", None, None),
                candidate_tree.FrozenEntry("replace.txt", b"frozen bytes\n", "100755"),
                candidate_tree.FrozenEntry("new-link", b"replace.txt", "120000"),
            ),
            base_ref="HEAD",
        )
        assert not (tree.root / "delete.txt").exists()
        assert (tree.root / "replace.txt").read_bytes() == b"frozen bytes\n"
        assert (tree.root / "replace.txt").stat().st_mode & 0o111
        assert (tree.root / "new-link").is_symlink()
        assert os.readlink(tree.root / "new-link") == "replace.txt"
    return 6


def _check_nested_identity_candidate() -> int:
    bare = "biz" + "ops"
    cases = {
        "nested_mapping.py": (f'payload = {{"bundle": {{"name": "{bare}"}}}}  # user-created instance name\n'),
        "nested_subscript.py": (f'payload["bundle"]["name"] = "{bare}"  # user-created instance name\n'),
        "deep_mapping.py": (f'payload = {{"provenance": {{"bundle": {{"name": "{bare}"}}}}}}  # user-created instance name\n'),
        "nested.yaml": f"bundle:\n  name: {bare}  # user-created instance name\n",
        "multiline.yaml": f"profile_name:\n  {bare}  # business operations\n",
    }
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        for relpath, content in cases.items():
            _write(root, relpath, content)
        with _mock_base({}):
            with candidate_tree.build_candidate_tree(root, tuple(cases)) as candidate:
                occurrences = identity_gate.scan_paths(candidate.root, candidate.paths)
                assert len(occurrences) == len(cases)
                assert all(item.classification is None for item in occurrences)
    return len(cases) + 1


def _assert_step75_directory_scanner_selection(skill: str) -> None:
    step75_start = skill.index("**Scoped Step 7.5 for ordinary landings**")
    step75_end = skill.index("**Deploy collection trigger.**", step75_start)
    step75 = skill[step75_start:step75_end]
    assert 'if grep -Eq "$SCANNER_API_RE" "$smoke"; then' in step75 and '[ "$root" = "plugins" ] && [ "$smoke" = "solet_cli/tests/real_style_tree_2_smoke.py" ]' in step75, "Step 7.5 directory scanner selector is missing"
    assert ('if [ -s "$CANDIDATE_SCOPE_FILE" ] && grep -Eq \'(evaluate_repository|scan_repository)[[:space:]]*\\([[:space:]]*_REPO_ROOT|[[:alnum:]_]+[[:space:]]*\\([^)]*cwd[[:space:]]*=[[:space:]]*_REPO_ROOT\' "$smoke"; then selected=1; fi') in step75, "Step 7.5 real-root evaluator selector is missing"


def _assert_controller_delivery(skill: str) -> None:
    candidate_step = skill.index("### Step 9.25")
    role_check = skill.index("### Step 9.5")
    lane_branch_provision = skill.index("The spawn path already created `LANE_BRANCH` when it created this worktree.")
    assert candidate_step < role_check < lane_branch_provision
    candidate_section = skill[candidate_step:role_check]
    assert candidate_section.count("quality_gates/candidate_tree.py") == 1
    assert "Any non-zero exit means STOP: zero Git mutations" in candidate_section
    assert "do not create a branch, stage, or commit" in candidate_section
    stage_step = skill.index("### Step 11.5")
    commit_step = skill.index("### Step 12")
    assert lane_branch_provision < stage_step < commit_step
    assert "--staged" in skill[stage_step:commit_step]
    assert "git add -A\n" not in skill
    assert "staged-path equality" in skill
    assert "root-manifest" in skill[commit_step:]
    _assert_step75_directory_scanner_selection(skill)


def _assert_procedure_delivery(procedure: str, hook: str) -> None:
    assert procedure.count("quality_gates/candidate_tree.py") == 2
    assert "Any\nnon-zero exit is a stop with zero Git mutations" in procedure
    identity_gate_name = "macos_" + "bizops_identity_gate.py"
    assert identity_gate_name not in hook


def _check_delivery_order() -> int:
    # The delivery-order contract binds three origin-side surfaces (the
    # controller skill, the gate-procedure article, the tracked pre-commit
    # hook) that a seed bundle deliberately prunes. A pruned clone announces
    # itself by the factory provenance stamp at its root; there the contract
    # has no carriers to validate, so the check is out of scope rather than
    # silently green. In the origin checkout every read below stays required.
    if (_REPO_ROOT / "PROVENANCE.json").is_file():
        print("SKIP  delivery-order contract: origin-side surfaces are pruned from seed clones")
        return 0
    skill = (_REPO_ROOT / ".claude/skills/git-controller-commit/SKILL.md").read_text(encoding="utf-8")
    procedure = (_REPO_ROOT / "ananta/knowledge_bases/ananta_platform/22_testing/03_peer_precompletion_gate_procedure.md").read_text(encoding="utf-8")
    hook = (_REPO_ROOT / ".githooks/pre-commit").read_text(encoding="utf-8")
    _assert_controller_delivery(skill)
    _assert_procedure_delivery(procedure, hook)
    return 13


_BATCH_COMMAND = ("git", "cat-file", "--batch")
_BATCH_SCOPE = ("add.txt", "delete.txt", "new.txt", "old.txt")
identity_gate_name = "macos_" + "bizops_identity_gate.py"
_BATCH_GATE = f"quality_gates/{identity_gate_name}"


def _batch_fixture(repo: Path) -> dict[str, bytes]:
    """Create a disposable base and return the expected regular-file snapshot.

    Each binary blob carries its own ordinal and the full byte alphabet.
    The ordinal keeps Git from deduplicating the bulk requests, while the
    duplicate path verifies that one returned blob can serve two paths.

    Make the deletion and rename only in the worktree, where the overlay
    must find them. Keep the dirty out-of-scope file and stale gate outside
    that overlay so their committed bytes are the expected snapshot bytes.
    The relative link is checked as a link separately from regular files.
    """
    _git(repo, "init", "-q", "--object-format=sha1")
    # The commit must finish writing Git bytes before the custody census.
    _git(repo, "config", "gc.auto", "0")
    _git(repo, "config", "maintenance.auto", "false")
    files = {f"binary/{i:04x}.bin": i.to_bytes(4, "big") + bytes(range(256)) * 4 for i in range(4096)}
    files.update(
        {
            "quality_gates/__init__.py": b"",
            _BATCH_GATE: b'print("BATCH_CANDIDATE_GATE")\n',
            "delete.txt": b"delete me",
            "old.txt": b"rename me",
            "outside.txt": b"committed",
            "run.sh": b"#!/bin/sh\nexit 0\n",
            "duplicate.bin": files["binary/0000.bin"],
        }
    )
    (repo / "binary").mkdir()
    (repo / "quality_gates").mkdir()
    for name, payload in files.items():
        (repo / name).write_bytes(payload)
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("run.sh")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Candidate Smoke", "-c", "user.email=candidate@example.invalid", "commit", "-qm", "base")
    (repo / "delete.txt").unlink()
    (repo / "old.txt").rename(repo / "new.txt")
    files["new.txt"] = files.pop("old.txt")
    del files["delete.txt"]
    files["add.txt"] = b"added overlay"
    (repo / "add.txt").write_bytes(files["add.txt"])
    _write(repo, "outside.txt", "dirty")
    _write(repo, _BATCH_GATE, 'print("BATCH_STALE_GATE")\n')
    return files


def _batch_cli_args(repo: Path) -> list[str]:
    scope = repo.parent / "scope"
    renames = repo.parent / "renames"
    scope.write_text("\n".join(_BATCH_SCOPE) + "\n", encoding="utf-8")
    renames.write_text("old.txt\tnew.txt\n", encoding="utf-8")
    return ["--repo-root", str(repo), "--base-ref", "HEAD", "--scope-file", str(scope), "--rename-file", str(renames), "--run-identity-gate"]


def _run_batch_cli(repo: Path) -> None:
    """Cover the candidate-local gate regression (iss_ec0db9c7 / iss_77fe09ad).

    The committed script and the dirty worktree copy emit different sentinels.
    The real CLI must execute the script from the materialized snapshot.
    The outer deadline serves both the historical pipe-based negative control
    and the normal smoke run. The dedicated process group gives the fixture
    ownership of Git and gate descendants if the CLI stalls.
    """
    started = monotonic()
    command = (sys.executable, str(_REPO_ROOT / "quality_gates/candidate_tree.py"), *_batch_cli_args(repo))
    with subprocess.Popen(command, cwd=repo, env=_fixture_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True) as child:
        try:
            stdout, stderr = child.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.communicate()
            raise
    assert child.returncode == 0, (child.returncode, stdout, stderr)
    assert "BATCH_CANDIDATE_GATE" in stdout and "BATCH_STALE_GATE" not in stdout + stderr
    assert "candidate_tree snapshot:" in stdout
    print(f"batch fixture CLI elapsed={monotonic() - started:.3f}s stdout={stdout!r} stderr={stderr!r}")


def _worktree_batch_bytes(repo: Path) -> dict[str, bytes]:
    return {str(path.relative_to(repo)): os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes() for path in repo.rglob("*") if ".git" not in path.relative_to(repo).parts and (path.is_symlink() or path.is_file())}


def _assert_batch_candidate(candidate: candidate_tree.CandidateTree, files: dict[str, bytes]) -> None:
    assert set(candidate.paths) == files.keys() | {"link"}
    assert candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest) == candidate.paths
    for name, payload in files.items():
        path = candidate.root / name
        assert path.read_bytes() == payload, name
        assert bool(path.stat().st_mode & 0o111) == (name == "run.sh"), name
    assert (candidate.root / "link").is_symlink()
    assert os.readlink(candidate.root / "link") == "run.sh"


def _check_blob_batch_transport() -> int:
    """Measure the exchange and verify the snapshot built from its response.

    Wrap only the batch command for transport assertions. Listing commands
    follow their ordinary path, and the measured batch still talks to Git.
    A separate CLI run drives the candidate-local gate with the same inputs.
    Compare source and object-store bytes only after both readers finish.
    """
    real_run = subprocess.run
    sizes: list[tuple[int, int]] = []

    def observe(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if tuple(command) != _BATCH_COMMAND:
            return real_run(command, **kwargs)
        assert all(key in kwargs and stat.S_ISREG(os.fstat(kwargs[key].fileno()).st_mode) for key in ("stdin", "stdout", "stderr")), "batch transport needs regular-file descriptors"
        assert kwargs.get("timeout") == 120, "batch transport needs its 120-second deadline"
        started = monotonic()
        result = real_run(command, **kwargs)
        sizes.append((os.fstat(kwargs["stdin"].fileno()).st_size, os.fstat(kwargs["stdout"].fileno()).st_size))
        print(f"batch exchange bytes={sizes[-1]} elapsed={monotonic() - started:.3f}s")
        return result

    with TemporaryDirectory() as temporary:
        repo = Path(temporary).resolve() / "repo"
        repo.mkdir()
        files = _batch_fixture(repo)
        before = (_worktree_batch_bytes(repo), _git_snapshot(repo))
        with patch.object(candidate_tree.subprocess, "run", side_effect=observe):
            with candidate_tree.build_candidate_tree(repo, _BATCH_SCOPE, base_ref="HEAD", renames=(candidate_tree.Rename(old="old.txt", new="new.txt"),)) as candidate:
                _assert_batch_candidate(candidate, files)
        assert len(sizes) == 1 and sizes[0][0] >= 4096 * 41 and sizes[0][1] >= 4 * 1024**2, sizes
        _run_batch_cli(repo)
        assert (_worktree_batch_bytes(repo), _git_snapshot(repo)) == before
    return 1


def _assert_batch_git_error(repo: Path, blob: candidate_tree._GitBlob, fragment: str) -> None:
    try:
        candidate_tree._git_blob_contents(repo, (blob,))
    except candidate_tree.CandidateGitError as exc:
        assert fragment in str(exc), str(exc)
    else:
        raise AssertionError(f"expected CandidateGitError containing {fragment!r}")


def _assert_batch_timeout(repo: Path, blob: candidate_tree._GitBlob) -> None:
    """Inject partial output and check the typed exception and CLI exit.

    A parser tripwire detects any attempt to consume the partial response.
    Empty stdout proves the CLI reached neither its snapshot report nor
    the fixture's identity-gate sentinel.
    """
    real_run = subprocess.run

    def timeout(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if tuple(command) == _BATCH_COMMAND:
            raise subprocess.TimeoutExpired(command, 120, output=b"partial header")
        return real_run(command, **kwargs)

    stdout, stderr = StringIO(), StringIO()
    with (
        patch.object(candidate_tree.subprocess, "run", side_effect=timeout),
        patch.object(candidate_tree, "_read_batch_blob", side_effect=AssertionError("parsed partial output")),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        _assert_batch_git_error(repo, blob, "timed out")
        assert candidate_tree.main(_batch_cli_args(repo)) == 70
    assert stdout.getvalue() == ""
    assert "candidate_tree CRASH: git cat-file --batch timed out" in stderr.getvalue()
    print(stderr.getvalue(), end="")


def _assert_stalled_batch_reaped(repo: Path, blob: candidate_tree._GitBlob) -> None:
    """Exercise real subprocess timeout cleanup without a 120-second sleep.

    Replace only the child command and the duration. Python still receives
    the production descriptors and owns the child's kill and wait path.
    Inspect its recorded return code without polling, which could itself reap
    the child and hide a cleanup regression.
    """
    real_run, real_popen = subprocess.run, subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []
    handles: list[Any] = []

    def track(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        child = cast("subprocess.Popen[bytes]", real_popen(*args, text=False, **kwargs))
        children.append(child)
        return child

    def stall(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert tuple(command) == _BATCH_COMMAND
        handles.extend(kwargs[key] for key in ("stdin", "stdout", "stderr"))
        kwargs["timeout"] = 0.2
        return real_run([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)

    with patch.object(subprocess, "Popen", side_effect=track), patch.object(subprocess, "run", side_effect=stall):
        _assert_batch_git_error(repo, blob, "timed out")
    assert len(children) == 1 and children[0].returncode == -signal.SIGKILL
    assert all(handle.closed for handle in handles)


def _assert_failed_batch_reads(repo: Path, blob: candidate_tree._GitBlob) -> None:
    oid = blob.object_id.encode("ascii")
    cases = (
        (1, b"", b"fixture stderr", "fixture stderr"),
        (0, b"", b"", "omitted a header"),
        (0, oid + b" missing\n", b"", "malformed"),
        (0, b"wrong blob 0\n\n", b"", "for blob"),
        (0, oid + b" tree 0\n\n", b"", "for blob"),
        (0, oid + b" blob invalid\n", b"", "malformed"),
        (0, oid + b" blob -1\n", b"", "malformed"),
        (0, oid + b" blob 3\nX\n", b"", "truncated"),
        (0, oid + b" blob 1\nX\nextra", b"", "trailing bytes"),
    )

    for code, stdout, stderr, fragment in cases:

        def respond(command: list[str], *, output: bytes = stdout, diagnostic: bytes = stderr, returncode: int = code, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            assert tuple(command) == _BATCH_COMMAND
            kwargs["stdout"].write(output)
            kwargs["stderr"].write(diagnostic)
            return subprocess.CompletedProcess(command, returncode)

        with patch.object(candidate_tree.subprocess, "run", side_effect=respond):
            _assert_batch_git_error(repo, blob, fragment)


def _check_blob_batch_failures() -> int:
    with TemporaryDirectory() as temporary:
        repo = Path(temporary).resolve() / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _write(repo, _BATCH_GATE, 'print("UNEXPECTED_GATE")\n')
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=Candidate Smoke", "-c", "user.email=candidate@example.invalid", "commit", "-qm", "base")
        (blob,) = candidate_tree._git_tree_blobs(repo, "HEAD")
        _assert_batch_timeout(repo, blob)
        _assert_stalled_batch_reaped(repo, blob)
        _assert_failed_batch_reads(repo, blob)
        with patch.object(candidate_tree, "TemporaryFile", side_effect=OSError("fixture spool failure")):
            _assert_batch_git_error(repo, blob, "fixture spool failure")
        with patch.object(subprocess, "run", side_effect=OSError("fixture launch failure")):
            _assert_batch_git_error(repo, blob, "fixture launch failure")
    return 1


def _check_hostile_git_environment() -> int:
    with TemporaryDirectory() as temporary:
        workspace = Path(temporary).resolve()
        repo = workspace / "source"
        repo.mkdir()
        _build_fixture_repo(repo)
        foreign = _foreign_repo(workspace)
        before = _git_snapshot(repo, foreign)
        for number, hostile in enumerate(_hostile_git_cases(foreign)):
            with patch.dict(os.environ, _safe_env() | hostile, clear=True):
                ambient = dict(os.environ)
                candidate = candidate_tree.materialize_candidate_tree(repo, workspace / f"tree-{number}", ("src/overlay.txt",), base_ref="HEAD")
                assert (candidate.root / "src/stable.txt").read_bytes() == b"stable base\n", "MATERIALIZED_TREE_IS_REQUESTED"
                assert "foreign-only.txt" not in candidate.paths, "MATERIALIZED_TREE_IS_REQUESTED"
                assert candidate_tree.validate_candidate_manifest(candidate.root, candidate.manifest) == candidate.paths
                assert (candidate.root / "link").is_symlink()
                assert (candidate.root / "scripts/run.sh").stat().st_mode & 0o111
                staged = candidate_tree.materialize_staged_tree(repo, workspace / f"staged-{number}", ("other_lane/protected.txt", "other_lane/added.txt"), base_ref="HEAD")
                assert (staged.root / "other_lane/protected.txt").read_bytes() == b"other lane STAGED bytes\n", "STAGED_TREE_IS_REQUESTED"
                assert dict(os.environ) == ambient, "CALLER_ENVIRONMENT_UNCHANGED"
        assert _git_snapshot(repo, foreign) == before, "SOURCE_AND_FOREIGN_BYTES_UNCHANGED"
    return 78


def main() -> int:
    check_count = _check_hostile_git_environment()
    check_count += _check_blob_batch_transport()
    check_count += _check_blob_batch_failures()
    check_count += _check_overlay_and_isolation()
    check_count += _check_explicit_manifest_evaluation()
    check_count += _check_censusable_manifest_excludes_symlinks()
    check_count += _check_manifest_fail_closed()
    check_count += _check_git_pointer_file_refused()
    check_count += _check_invalid_inputs()
    check_count += _check_raw_git_tree_bytes()
    check_count += _check_portable_path_integrity()
    check_count += _check_path_type_transitions()
    check_count += _check_mode_fidelity()
    check_count += _check_external_aggregation_symlink()
    check_count += _check_tracked_generated_artifact_refused()
    check_count += _check_staged_snapshot()
    check_count += _check_frozen_entry_composition()
    check_count += _check_nested_identity_candidate()
    check_count += _check_delivery_order()
    print(f"candidate_tree_smoke OK: {check_count} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
