"""RED tests: slop-lint exempts trusted, lease-frozen test files from the complexity rule.

Owner decision 2026-12-04 (rizzstack#90 OR-0116). A frozen RED test file is
fixed by its contract and no slice may edit it, so its complexity cannot be
refactored; until now each one needed a separate baseline PR that a reviewer
could not verify from a one-line diff.

v2 of the contract answers the host review of the v1 lease PR:

* A file qualifies by its own path, not by what a lease calls it: it must be
  ``tests/**/test_*.py`` and be named in a lease's ``scope.test_files``.
* Lease data is trusted only when it is committed at a revision the caller
  names with ``--frozen-tests-from REV`` (in CI, the base the change is merged
  into). A lease that is only in the working tree, or only in the change under
  review, exempts nothing. Without the option nothing is exempt.
* A lease whose ``test_files`` holds any entry that is not a clean relative
  path string contributes nothing at all.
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
WORKFLOW = ROOT / ".github" / "workflows" / "slop-lint.yml"

COMPLEX = "def f(x):\n" + "".join(
    f"    if x == {i}:\n        return {i}\n" for i in range(12)
) + "    return -1\n"
MUTABLE = "def g(a=[]):\n    return a\n"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=dict(os.environ, **GIT_ENV),
        capture_output=True, text=True, timeout=60, check=True,
    )
    return result.stdout.strip()


def commit_all(cwd: Path) -> str:
    """Commit the whole tree and return the new revision."""
    if not (cwd / ".git").exists():
        git(cwd, "init", "-q")
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "--allow-empty", "-m", "snapshot")
    return git(cwd, "rev-parse", "HEAD")


def run(cwd: Path, *extra: str, baseline: dict | None = None) -> subprocess.CompletedProcess:
    base = cwd.parent / f"{cwd.name}-baseline.json"
    base.write_text(json.dumps(baseline or {}), encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(SLOP), **GIT_ENV)
    return subprocess.run(
        [sys.executable, "-m", "slop_lint", "check", ".", "--baseline", str(base),
         "--pass-on-unpruned", *extra],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
    )


def lease(cwd: Path, name: str, test_files, **extra) -> None:
    leases = cwd / ".rizzstack" / "leases"
    leases.mkdir(parents=True, exist_ok=True)
    body = {"id": name, "scope": {"assigned_files": ["pkg/code.py"], "test_files": test_files}}
    body.update(extra)
    (leases / f"{name}.json").write_text(json.dumps(body), encoding="utf-8")


def write(cwd: Path, rel: str, text: str) -> None:
    path = cwd / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")


def trusted(cwd: Path, test_files) -> str:
    """Commit a lease naming test_files and return the revision it is trusted at."""
    lease(cwd, "slice-a", test_files)
    return commit_all(cwd)


def complexity_paths(result: subprocess.CompletedProcess) -> set[str]:
    return {line.split(":", 1)[0] for line in result.stdout.splitlines() if ": complexity:" in line}


# AC-001: a test file a trusted lease freezes has no complexity finding.
def test_a_trusted_frozen_test_file_is_exempt_from_complexity(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    rev = trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "complexity" not in result.stdout


def test_a_nested_frozen_test_file_is_exempt(tmp_path: Path) -> None:
    write(tmp_path, "tests/unit/test_deep.py", COMPLEX)
    rev = trusted(tmp_path, ["tests/unit/test_deep.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 0, result.stdout + result.stderr


# AC-002: the exemption is the complexity rule only.
def test_other_rules_still_apply_to_a_frozen_test_file(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX + "\n\n" + MUTABLE)
    rev = trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 1
    assert "mutable-default-arg" in result.stdout
    assert "complexity" not in result.stdout


# AC-003: a test file no trusted lease names is unchanged.
def test_an_unleased_test_file_still_fails_complexity(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    write(tmp_path, "tests/test_other.py", COMPLEX)
    rev = trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 1
    assert complexity_paths(result) == {"tests/test_other.py"}


# AC-004: a file qualifies by its own path, whatever a lease calls it.
@pytest.mark.parametrize(
    "named",
    ["pkg/code.py", "pkg/test_code.py", "tests/helpers.py", "tests/conftest.py", "test_root.py",
     "tests/test_data.txt"],
)
def test_a_lease_cannot_exempt_a_file_outside_tests_test_py(tmp_path: Path, named: str) -> None:
    source = COMPLEX if named.endswith(".py") else "x"
    write(tmp_path, named, source)
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    rev = trusted(tmp_path, [named, "tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    expected = {named} if named.endswith(".py") else set()
    assert complexity_paths(result) == expected
    assert result.returncode == (1 if expected else 0)


# AC-005: lease data is trusted only when committed at the named revision.
def test_without_the_option_nothing_is_exempt(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path)
    assert result.returncode == 1
    assert complexity_paths(result) == {"tests/test_frozen.py"}


def test_a_working_tree_lease_is_not_trusted(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    rev = commit_all(tmp_path)
    lease(tmp_path, "unapproved", ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 1
    assert complexity_paths(result) == {"tests/test_frozen.py"}


def test_a_lease_committed_after_the_trusted_revision_is_not_trusted(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    rev = commit_all(tmp_path)
    trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 1
    assert complexity_paths(result) == {"tests/test_frozen.py"}


def test_a_working_tree_edit_cannot_widen_a_trusted_lease(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    write(tmp_path, "tests/test_other.py", COMPLEX)
    rev = trusted(tmp_path, ["tests/test_frozen.py"])
    lease(tmp_path, "slice-a", ["tests/test_frozen.py", "tests/test_other.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 1
    assert complexity_paths(result) == {"tests/test_other.py"}


@pytest.mark.parametrize("rev", ["0" * 40, "no-such-ref"])
def test_an_unresolvable_revision_is_a_usage_error(tmp_path: Path, rev: str) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 2
    assert "--frozen-tests-from" in result.stderr
    assert "unrecognized" not in result.stderr, "the option itself must be accepted"


def test_outside_a_git_repository_the_option_is_a_usage_error(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    lease(tmp_path, "slice-a", ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", "HEAD")
    assert result.returncode == 2
    assert "--frozen-tests-from" in result.stderr
    assert "unrecognized" not in result.stderr, "the option itself must be accepted"


# AC-006: a malformed trusted lease contributes nothing at all.
@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        json.dumps([]),
        json.dumps({"scope": {}}),
        json.dumps({"scope": {"test_files": "tests/test_frozen.py"}}),
        json.dumps({"scope": {"test_files": ["tests/test_frozen.py", 7]}}),
        json.dumps({"scope": {"test_files": ["tests/test_frozen.py", "../outside/test_x.py"]}}),
        json.dumps({"scope": {"test_files": ["tests/test_frozen.py", "/abs/tests/test_x.py"]}}),
        json.dumps({"scope": {"test_files": ["tests/test_frozen.py", "tests\\test_x.py"]}}),
        json.dumps({"scope": {"test_files": ["tests/test_frozen.py", "tests/../tests/test_x.py"]}}),
    ],
)
def test_a_malformed_trusted_lease_exempts_nothing(tmp_path: Path, bad: str) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    leases = tmp_path / ".rizzstack" / "leases"
    leases.mkdir(parents=True)
    (leases / "bad.json").write_text(bad, encoding="utf-8")
    rev = commit_all(tmp_path)
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 1
    assert complexity_paths(result) == {"tests/test_frozen.py"}


def test_a_malformed_lease_does_not_cancel_a_good_one(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    leases = tmp_path / ".rizzstack" / "leases"
    leases.mkdir(parents=True)
    (leases / "bad.json").write_text("not json", encoding="utf-8")
    rev = trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev)
    assert result.returncode == 0, result.stdout + result.stderr


# AC-007: baseline entries for an exempt file become stale, not new failures.
def test_an_existing_baseline_entry_for_a_frozen_file_is_only_stale(tmp_path: Path) -> None:
    write(tmp_path, "tests/test_frozen.py", COMPLEX)
    rev = trusted(tmp_path, ["tests/test_frozen.py"])
    result = run(tmp_path, "--frozen-tests-from", rev,
                 baseline={"tests/test_frozen.py": {"complexity": 1}})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "stale baseline entry: tests/test_frozen.py: complexity" in result.stderr


# AC-008: the repository's own committed leases are honoured from its root.
def test_the_workflow_repository_leases_exempt_their_frozen_tests() -> None:
    names = git(ROOT, "ls-tree", "--name-only", "HEAD", ".rizzstack/leases/").splitlines()
    frozen = set()
    for name in names:
        body = json.loads(git(ROOT, "show", f"HEAD:{name}"))
        frozen.update(body.get("scope", {}).get("test_files", []))
    assert "tests/test_rails_ledger_watch.py" in frozen
    env = dict(os.environ, PYTHONPATH=str(SLOP))
    result = subprocess.run(
        [sys.executable, "-m", "slop_lint", "check", ".", "--baseline", "slop-baseline.json",
         "--pass-on-unpruned", "--frozen-tests-from", "HEAD"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
    )
    assert result.returncode in (0, 1), result.stderr
    reported = complexity_paths(result)
    assert not (reported & frozen), sorted(reported & frozen)


# AC-009: CI names the trusted revision: the base the change merges into.
def test_ci_passes_the_merge_base_as_the_trusted_revision() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "fetch-depth: 0" in text
    assert "--frozen-tests-from" in text
    for source in ("github.event.pull_request.base.sha", "github.event.merge_group.base_sha",
                   "github.event.before"):
        assert source in text, source
    assert "head.sha" not in text and "head_sha" not in text
