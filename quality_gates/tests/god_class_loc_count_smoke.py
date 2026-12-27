#!/usr/bin/env python3
"""Pin the god-class gate's coherence-aware and raw LOC counts."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

GATE = Path(__file__).resolve().parents[1] / "god_class_check.py"


def _reported_loc(path: Path, *flags: str) -> int:
    result = subprocess.run(
        [sys.executable, str(GATE), "--loc-max", "0", *flags, str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    match = re.search(r"\bExample: loc=(\d+) \(>0\)", result.stdout)
    assert match is not None, result.stdout
    return int(match[1])


def _check_counts(path: Path) -> None:
    header = 'class Example:\n    """Example.\n    # Still string content."""\n'
    helper = "\n    # Helper documentation.\n    def _helper(self):\n        pass\n"
    for excluded_count in (1, 50):
        excluded = "".join(f"\n    # Process banner {index}.\n    @platform_process\n    def process_{index}(self):\n        pass\n" for index in range(excluded_count))
        source = header + excluded + helper
        path.write_text(source, encoding="utf-8")
        assert _reported_loc(path) == len((header + helper).splitlines())
        assert _reported_loc(path, "--raw") == len(source.splitlines())

    source = header + helper
    path.write_text(source, encoding="utf-8")
    assert _reported_loc(path) == len(source.splitlines())


def _public_methods(path: Path, *flags: str) -> int:
    result = subprocess.run(
        [sys.executable, str(GATE), "--public-methods-max", "0", *flags, str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return 0
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    match = re.search(r"\bExample: public_methods=(\d+) \(>0\)", result.stdout)
    assert match is not None, result.stdout
    return int(match[1])


def _check_declarations(path: Path) -> None:
    header = 'class Example{bases}:\n    """Example."""\n'
    helper = "\n    def _helper(self):\n        return 1\n"
    empty_bodies = ('        """Declared."""\n', "        ...\n", "        pass\n", '        """Declared."""\n        ...\n')

    def measure(bases: str, members: str) -> tuple[int, int]:
        source = header.format(bases=bases) + members + helper
        path.write_text(source, encoding="utf-8")
        return _reported_loc(path), _public_methods(path)

    def declared(marker: str) -> str:
        return "".join(f"\n{marker}    def declared_{index}(self):\n{body}" for index, body in enumerate(empty_bodies)) + f"\n{marker}    async def declared_async(self):\n        ...\n"

    def left_out(bases: str, members: str) -> None:
        bare_loc = len((header.format(bases=bases) + helper).splitlines())
        assert measure(bases, members) == (bare_loc, 0), (bases, members)
        assert _reported_loc(path, "--raw") == len((header.format(bases=bases) + members + helper).splitlines())
        assert _public_methods(path, "--raw") == members.count("def ")

    def counted(bases: str, members: str) -> None:
        full_loc = len((header.format(bases=bases) + members + helper).splitlines())
        assert measure(bases, members) == (full_loc, members.count("def ")), (bases, members)

    for marker in ("    @abstractmethod\n", "    @abc.abstractmethod\n"):
        left_out("(ABC)", declared(marker))
    for bases in ("(Protocol)", "(typing.Protocol)", "(Protocol[T])", "(typing.Protocol[T])"):
        left_out(bases, declared(""))

    counted("(ABC)", "\n    @abstractmethod\n    def coded(self):\n        return 1\n")
    counted("(ABC)", '\n    @abstractmethod\n    def coded(self):\n        """Declared."""\n        return 1\n')
    counted("(Protocol)", '\n    def coded(self):\n        """Declared."""\n        return 1\n')
    for bases in ("", "(SomethingProtocol)", "(Base[Protocol])"):
        counted(bases, declared(""))

    # One name, two methods: each is judged by itself.
    empty = "\n    @abstractmethod\n    def twice(self):\n        ...\n"
    coded = "\n    @abstractmethod\n    def twice(self):\n        return 1\n"
    for members in (empty + coded, coded + empty):
        loc, public = measure("(ABC)", members)
        assert (loc, public) == (len((header.format(bases="(ABC)") + coded + helper).splitlines()), 1), (loc, public)

    # Declarations do not hide a class that holds too much code.
    methods = "".join(f"\n    def coded_{index}(self):\n        return {index}\n" for index in range(16))
    path.write_text(header.format(bases="(ABC)") + declared("    @abstractmethod\n") + methods, encoding="utf-8")
    result = subprocess.run([sys.executable, str(GATE), str(path)], capture_output=True, text=True, check=False)
    assert result.returncode == 2 and "public_methods=16 (>15)" in result.stdout, result.stdout
    assert _public_methods(path, "--raw") == 16 + len(empty_bodies) + 1


if __name__ == "__main__":
    with TemporaryDirectory() as temp_dir:
        _check_counts(Path(temp_dir) / "example.py")
        _check_declarations(Path(temp_dir) / "example.py")
    print("PASS: excluded-method gaps, raw LOC, LOC without excluded methods, and declarations without a body")
