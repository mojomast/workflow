"""RED tests: slop-lint exempts lease-frozen test files from the complexity rule.

Owner decision 2026-12-04 (rizzstack#90 OR-0116). A frozen RED test file is
fixed by its contract and no slice may edit it, so its complexity cannot be
refactored; until now each one needed a separate baseline PR that a reviewer
could not verify from a one-line diff. The exemption is mechanical: a file
named in the ``scope.test_files`` of any lease under ``.rizzstack/leases/`` in
the directory slop-lint runs from is skipped by the ``complexity`` rule only.
Every other rule still applies to it, and every other file is unchanged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SLOP = ROOT / "tools" / "slop-lint"

COMPLEX = "def f(x):\n" + "".join(
    f"    if x == {i}:\n        return {i}\n" for i in range(12)
) + "    return -1\n"
MUTABLE = "def g(a=[]):\n    return a\n"


def run(cwd: Path, *paths: str, baseline: dict | None = None) -> subprocess.CompletedProcess:
    base = cwd / "slop-baseline.json"
    base.write_text(json.dumps(baseline or {}), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(SLOP))
    return subprocess.run(
        [sys.executable, "-m", "slop_lint", "check", *(paths or (".",)), "--baseline", str(base),
         "--pass-on-unpruned"],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
    )


def lease(cwd: Path, name: str, test_files: list, **extra) -> None:
    leases = cwd / ".rizzstack" / "leases"
    leases.mkdir(parents=True, exist_ok=True)
    body = {"id": name, "scope": {"assigned_files": ["pkg/code.py"], "test_files": test_files}}
    body.update(extra)
    (leases / f"{name}.json").write_text(json.dumps(body), encoding="utf-8")


def write(cwd: Path, rel: str, text: str) -> None:
    path = cwd / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


# AC-001: a frozen test file's complexity finding is not reported.
def test_a_lease_frozen_test_file_is_exempt_from_complexity(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    lease(tmp_path, "slice-a", ["tests/test_frozen.py"])
    result = run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "complexity" not in result.stdout


# AC-002: the exemption is the complexity rule only.
def test_other_rules_still_apply_to_a_frozen_test_file(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX + "\n\n" + MUTABLE)
    lease(tmp_path, "slice-a", ["tests/test_frozen.py"])
    result = run(tmp_path)
    assert result.returncode == 1
    assert "tests/test_frozen.py:" in result.stdout
    assert "mutable-default-arg" in result.stdout
    assert "complexity" not in result.stdout


# AC-003: files not named by a lease are unchanged, tests or not.
def test_an_unleased_test_file_still_fails_complexity(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    write(tmp_path, "tests/test_other.py", COMPLEX)
    lease(tmp_path, "slice-a", ["tests/test_frozen.py"])
    result = run(tmp_path)
    assert result.returncode == 1
    assert "tests/test_other.py:1: complexity" in result.stdout
    assert "tests/test_frozen.py" not in result.stdout


def test_a_leased_product_file_is_not_exempt(tmp_path: Path) -> None:
    write(tmp_path, "pkg/code.py", COMPLEX)
    lease(tmp_path, "slice-a", ["tests/test_frozen.py"])
    result = run(tmp_path)
    assert result.returncode == 1
    assert "pkg/code.py:1: complexity" in result.stdout


def test_with_no_leases_directory_nothing_is_exempt(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    result = run(tmp_path)
    assert result.returncode == 1
    assert "tests/test_frozen.py:1: complexity" in result.stdout


# AC-004: only well-formed leases count, and a lease cannot reach outside the tree.
@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        json.dumps({"scope": {"test_files": "tests/test_frozen.py"}}),
        json.dumps({"scope": {"test_files": [7]}}),
        json.dumps({"scope": {}}),
        json.dumps([]),
    ],
)
def test_a_malformed_lease_exempts_nothing(tmp_path: Path, bad: str) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    leases = tmp_path / ".rizzstack" / "leases"
    leases.mkdir(parents=True)
    (leases / "bad.json").write_text(bad, encoding="utf-8")
    result = run(tmp_path)
    assert result.returncode == 1
    assert "tests/test_frozen.py:1: complexity" in result.stdout


@pytest.mark.parametrize("escape", ["../outside/test_x.py", "/abs/test_x.py", "tests/../../x.py"])
def test_a_lease_path_outside_the_tree_is_ignored(tmp_path: Path, escape: str) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    lease(tmp_path, "slice-a", [escape])
    result = run(tmp_path)
    assert result.returncode == 1
    assert "tests/test_frozen.py:1: complexity" in result.stdout


# AC-005: baseline entries for an exempt file become stale, not new failures.
def test_an_existing_baseline_entry_for_a_frozen_file_is_only_stale(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    lease(tmp_path, "slice-a", ["tests/test_frozen.py"])
    result = run(tmp_path, baseline={"tests/test_frozen.py": {"complexity": 1}})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "stale baseline entry: tests/test_frozen.py: complexity" in result.stderr


# AC-006: the repository's own leases are honoured from its root.
def test_the_workflow_repository_leases_exempt_their_frozen_tests() -> None:
    leases = sorted((ROOT / ".rizzstack" / "leases").glob("*.json"))
    frozen = set()
    for path in leases:
        body = json.loads(path.read_text(encoding="utf-8"))
        frozen.update(body.get("scope", {}).get("test_files", []))
    assert "tests/test_rails_ledger_watch.py" in frozen
    env = dict(os.environ, PYTHONPATH=str(SLOP))
    result = subprocess.run(
        [sys.executable, "-m", "slop_lint", "check", ".", "--baseline", "slop-baseline.json",
         "--pass-on-unpruned"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
    )
    reported = {line.split(":", 1)[0] for line in result.stdout.splitlines() if ": complexity:" in line}
    assert not (reported & frozen), sorted(reported & frozen)
