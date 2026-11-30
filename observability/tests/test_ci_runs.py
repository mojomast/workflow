"""RED tests for ci.run/v1 rows built from mock `gh run view` JSON.

Contract: obs-ci-runs (acdd/1). At this revision ``observability/ci_runs.py`` and
``observability/cli_ci_runs.py`` do not exist, so every test that needs them
fails inside the test body (never at collection): the RED set is test-level.

The merged schema (``observability/schemas/ci-run.schema.json``, #153) types
``shard`` as ``integer|null`` and forbids additional properties, so a row
carries the shard INDEX; ``parse_shard()`` returns the full
``{"index": i, "total": n}`` pair. The fixtures are hand-built mock gh JSON with
every identifying value replaced by ``scrubbed`` (see fixtures/ci_runs/README.md).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

HERE = Path(__file__).resolve().parent
OBS = HERE.parent
REPO_ROOT = OBS.parent
FIXTURES = HERE / "fixtures" / "ci_runs"
SCHEMAS = OBS / "schemas"

for _path in (str(REPO_ROOT), str(OBS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from validate import Validator  # noqa: E402  (needs OBS on sys.path)

REPO_SLUG = "mojomast/example"
RUN_SHA = "0123456789abcdef0123456789abcdef01234567"
ROW_PROPERTIES = (
    "schema",
    "schema_version",
    "ts",
    "repo",
    "workflow",
    "job",
    "shard",
    "sha",
    "run_attempt",
    "event",
    "conclusion",
    "queued_s",
    "duration_s",
    "flake",
    "mq_wait_s",
    "pr_number",
)

WRAPPER_SOURCE = '''\
"""Run the ci-runs CLI with sockets and subprocesses refused."""

import os
import runpy
import socket
import subprocess
import sys

cli = sys.argv[1]
sys.argv = [cli]
sys.path.insert(0, os.path.dirname(os.path.abspath(cli)))


def blocked(*args, **kwargs):
    raise AssertionError("the ci-runs CLI used the network or a subprocess")


socket.socket = blocked
socket.create_connection = blocked
socket.getaddrinfo = blocked
subprocess.run = blocked
subprocess.Popen = blocked
subprocess.check_output = blocked
os.system = blocked
runpy.run_path(cli, run_name="__main__")
'''


def fixture(name: str):
    """Load one mock gh payload."""
    with (FIXTURES / name).open(encoding="utf-8") as handle:
        return json.load(handle)


def load_ci_runs():
    """Import the builder under test; a missing module fails the test, not collection."""
    import importlib

    for name in ("observability.ci_runs", "ci_runs"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    raise AssertionError(
        "observability/ci_runs.py is missing: ci.run/v1 rows cannot be built yet"
    )


def row_for(rows, job_name: str) -> dict:
    """The one row for a job name."""
    for row in rows:
        if row.get("job") == job_name:
            return row
    raise AssertionError(f"no row for job {job_name!r}: {[row.get('job') for row in rows]}")


def pr_rows(attempts=()) -> list:
    """Rows for the recorded pull_request run, with optional earlier attempts."""
    return load_ci_runs().build_rows(
        fixture("run_pull_request.json"),
        fixture("jobs_pull_request.json"),
        repo=REPO_SLUG,
        attempts=attempts,
    )


def merge_rows() -> list:
    """Rows for the recorded merge_group run."""
    return load_ci_runs().build_rows(
        fixture("run_merge_group.json"),
        fixture("jobs_merge_group.json"),
        repo=REPO_SLUG,
    )


def missing_rows() -> list:
    """Rows for the queued run whose jobs lack timestamps."""
    return load_ci_runs().build_rows(
        fixture("run_missing_timestamps.json"),
        fixture("jobs_missing_timestamps.json"),
        repo=REPO_SLUG,
    )


class ShardParseTests(unittest.TestCase):
    """Shard parsing from job names: `test (3/8)` is index 3 of 8."""

    def test_a_sharded_job_name_parses_its_index_and_total(self) -> None:
        parse_shard = load_ci_runs().parse_shard
        self.assertEqual(parse_shard("test (3/8)"), {"index": 3, "total": 8})
        self.assertEqual(parse_shard("verify (12/16)"), {"index": 12, "total": 16})

    def test_a_job_name_without_a_marker_parses_to_none(self) -> None:
        parse_shard = load_ci_runs().parse_shard
        self.assertIsNone(parse_shard("lint"))
        self.assertIsNone(parse_shard("test"))

    def test_a_parenthetical_that_is_not_a_fraction_is_not_a_shard(self) -> None:
        parse_shard = load_ci_runs().parse_shard
        for name in ("test (pytest 8)", "test (ubuntu-24.04)", "test (3-8)", "test 3/8"):
            with self.subTest(name=name):
                self.assertIsNone(parse_shard(name))

    def test_an_index_outside_its_total_is_not_a_shard(self) -> None:
        parse_shard = load_ci_runs().parse_shard
        for name in ("test (0/8)", "test (9/8)", "test (/8)", "test (3/)"):
            with self.subTest(name=name):
                self.assertIsNone(parse_shard(name))


class ShardRowTests(unittest.TestCase):
    """The row carries the shard index as the merged schema's integer."""

    def test_a_row_carries_the_shard_index_as_an_integer(self) -> None:
        row = row_for(pr_rows(), "test (3/8)")
        self.assertEqual(row["shard"], 3)
        self.assertIsInstance(row["shard"], int)

    def test_a_row_without_a_marker_has_a_null_shard(self) -> None:
        self.assertIsNone(row_for(pr_rows(), "lint")["shard"])


class TimingTests(unittest.TestCase):
    """queued_s = started - created; duration_s = completed - started; null, never 0."""

    def test_queued_seconds_is_the_wait_from_created_to_started(self) -> None:
        rows = pr_rows()
        self.assertEqual(row_for(rows, "test (1/8)")["queued_s"], 15)
        self.assertEqual(row_for(rows, "test (3/8)")["queued_s"], 63)
        self.assertEqual(row_for(rows, "lint")["queued_s"], 6)

    def test_duration_seconds_is_the_time_from_started_to_completed(self) -> None:
        rows = pr_rows()
        self.assertEqual(row_for(rows, "test (1/8)")["duration_s"], 150)
        self.assertEqual(row_for(rows, "test (3/8)")["duration_s"], 135)
        self.assertEqual(row_for(rows, "lint")["duration_s"], 45)

    def test_a_missing_started_at_yields_null_never_zero(self) -> None:
        row = row_for(missing_rows(), "test (1/8)")
        self.assertIsNone(row["queued_s"])
        self.assertIsNone(row["duration_s"])

    def test_a_running_job_has_a_null_duration_and_its_start_as_ts(self) -> None:
        row = row_for(missing_rows(), "test (2/8)")
        self.assertEqual(row["queued_s"], 26)
        self.assertIsNone(row["duration_s"])
        self.assertEqual(row["ts"], "2026-11-24T23:00:30Z")

    def test_a_completed_at_before_started_at_is_null_not_negative(self) -> None:
        jobs = fixture("jobs_pull_request.json")
        jobs["jobs"][1]["completedAt"] = "2026-11-24T20:01:00Z"  # before startedAt 20:01:10Z
        rows = load_ci_runs().build_rows(
            fixture("run_pull_request.json"), jobs, repo=REPO_SLUG
        )
        self.assertIsNone(row_for(rows, "test (3/8)")["duration_s"])

    def test_a_job_without_a_timestamp_takes_the_run_created_at_as_ts(self) -> None:
        row = row_for(missing_rows(), "lint")
        self.assertEqual(row["ts"], "2026-11-24T23:00:00Z")

    def test_a_row_that_cannot_be_timestamped_is_refused(self) -> None:
        run = fixture("run_missing_timestamps.json")
        del run["createdAt"]
        with self.assertRaises(ValueError):
            load_ci_runs().build_rows(
                run, fixture("jobs_missing_timestamps.json"), repo=REPO_SLUG
            )


class DeltaTests(unittest.TestCase):
    """The pure timestamp delta helper: seconds, null, never negative."""

    def test_the_delta_helper_is_null_when_either_end_is_missing(self) -> None:
        delta = load_ci_runs().timestamp_delta
        self.assertIsNone(delta(None, "2026-11-24T20:01:10Z"))
        self.assertIsNone(delta("2026-11-24T20:00:07Z", None))
        self.assertIsNone(delta(None, None))

    def test_the_delta_helper_is_null_for_an_unparseable_timestamp(self) -> None:
        delta = load_ci_runs().timestamp_delta
        self.assertIsNone(delta("2026-11-24T20:00:07Z", "not a timestamp"))
        self.assertIsNone(delta("", "2026-11-24T20:01:10Z"))

    def test_the_delta_helper_compares_offsets_as_instants(self) -> None:
        delta = load_ci_runs().timestamp_delta
        self.assertEqual(delta("2026-11-24T21:00:00+01:00", "2026-11-24T20:00:30Z"), 30)

    def test_the_delta_helper_refuses_a_negative_delta(self) -> None:
        delta = load_ci_runs().timestamp_delta
        self.assertIsNone(delta("2026-11-24T20:01:10Z", "2026-11-24T20:00:07Z"))


class FlakeTests(unittest.TestCase):
    """flake: a job that failed at this sha and passed on a later attempt at the same sha."""

    def test_a_failure_then_a_pass_on_the_next_attempt_is_a_flake(self) -> None:
        rows = pr_rows(attempts=[fixture("attempt_1.json")])
        self.assertTrue(row_for(rows, "test (3/8)")["flake"])

    def test_the_failed_attempt_of_a_flaking_job_also_carries_the_flake(self) -> None:
        attempt = fixture("attempt_1.json")
        run = dict(fixture("run_pull_request.json"), attempt=1, conclusion="failure")
        rows = load_ci_runs().build_rows(
            run,
            attempt["jobs"],
            repo=REPO_SLUG,
            attempts=[
                {
                    "attempt": 2,
                    "headSha": RUN_SHA,
                    "jobs": fixture("jobs_pull_request.json")["jobs"],
                }
            ],
        )
        self.assertTrue(row_for(rows, "test (3/8)")["flake"])

    def test_a_single_failure_that_never_passed_is_not_a_flake(self) -> None:
        rows = load_ci_runs().build_rows(
            fixture("run_failed_only.json"),
            fixture("jobs_failed_only.json"),
            repo=REPO_SLUG,
        )
        self.assertFalse(row_for(rows, "test (3/8)")["flake"])

    def test_a_job_that_passed_first_time_is_not_a_flake(self) -> None:
        rows = pr_rows(attempts=[fixture("attempt_1.json")])
        self.assertFalse(row_for(rows, "test (1/8)")["flake"])
        self.assertFalse(row_for(rows, "lint")["flake"])

    def test_a_cancelled_attempt_then_a_pass_is_not_a_flake(self) -> None:
        attempt = deepcopy(fixture("attempt_1.json"))
        attempt["jobs"][1]["conclusion"] = "cancelled"
        rows = pr_rows(attempts=[attempt])
        self.assertFalse(row_for(rows, "test (3/8)")["flake"])

    def test_an_attempt_at_another_sha_never_makes_a_flake(self) -> None:
        other_sha = deepcopy(fixture("attempt_1.json"))
        other_sha["headSha"] = "1111111111111111111111111111111111111111"
        self.assertFalse(row_for(pr_rows(attempts=[other_sha]), "test (3/8)")["flake"])
        nameless = deepcopy(fixture("attempt_1.json"))
        del nameless["headSha"]
        self.assertFalse(row_for(pr_rows(attempts=[nameless]), "test (3/8)")["flake"])

    def test_the_attempts_list_never_adds_rows(self) -> None:
        self.assertEqual(len(pr_rows(attempts=[fixture("attempt_1.json")])), 3)


class MqWaitTests(unittest.TestCase):
    """mq_wait_s: the created->started wait on merge_group runs, null elsewhere."""

    def test_a_merge_group_run_measures_the_wait_from_created_to_started(self) -> None:
        self.assertEqual(row_for(merge_rows(), "verify")["mq_wait_s"], 90)

    def test_a_non_merge_group_run_has_no_queue_wait(self) -> None:
        for row in pr_rows():
            self.assertIsNone(row["mq_wait_s"])

    def test_a_merge_group_run_with_no_started_at_has_no_queue_wait(self) -> None:
        run = fixture("run_merge_group.json")
        del run["startedAt"]
        rows = load_ci_runs().build_rows(
            run, fixture("jobs_merge_group.json"), repo=REPO_SLUG
        )
        self.assertIsNone(row_for(rows, "verify")["mq_wait_s"])


class RowShapeTests(unittest.TestCase):
    """One row per job, exactly the schema's properties, no repo-private data."""

    def test_one_row_per_job_in_job_order(self) -> None:
        self.assertEqual(
            [row["job"] for row in pr_rows()], ["test (1/8)", "test (3/8)", "lint"]
        )

    def test_every_row_validates_against_the_merged_schema(self) -> None:
        validator = Validator(SCHEMAS)
        rows = pr_rows(attempts=[fixture("attempt_1.json")]) + merge_rows() + missing_rows()
        for row in rows:
            with self.subTest(job=row["job"]):
                validator.validate_file(row, "ci-run.schema.json")

    def test_every_row_carries_exactly_the_schema_properties(self) -> None:
        with (SCHEMAS / "ci-run.schema.json").open(encoding="utf-8") as handle:
            properties = set(json.load(handle)["properties"])
        for row in pr_rows():
            with self.subTest(job=row["job"]):
                self.assertEqual(set(row), properties)

    def test_every_row_names_the_schema_and_its_version(self) -> None:
        for row in pr_rows():
            self.assertEqual(row["schema"], "ci.run/v1")
            self.assertEqual(row["schema_version"], "v1")

    def test_the_row_drops_every_field_outside_the_allowlist(self) -> None:
        source = json.dumps(
            [fixture("run_pull_request.json"), fixture("jobs_pull_request.json")],
            sort_keys=True,
        )
        rows = json.dumps(pr_rows(), sort_keys=True)
        for token in (
            "scrubbed",
            "node_id",
            "databaseId",
            "displayTitle",
            "headBranch",
            "logsUrl",
            "jobsUrl",
            "runnerName",
            "steps",
            "labels",
            "actor",
            "headCommit",
            "pullRequests",
        ):
            with self.subTest(token=token):
                self.assertIn(token, source)
                self.assertNotIn(token, rows)

    def test_the_jobs_document_and_a_bare_list_build_the_same_rows(self) -> None:
        builder = load_ci_runs()
        document = fixture("jobs_pull_request.json")
        self.assertEqual(
            builder.build_rows(
                fixture("run_pull_request.json"), document, repo=REPO_SLUG
            ),
            builder.build_rows(
                fixture("run_pull_request.json"), document["jobs"], repo=REPO_SLUG
            ),
        )

    def test_a_run_with_no_jobs_builds_no_rows(self) -> None:
        self.assertEqual(
            load_ci_runs().build_rows(
                fixture("run_pull_request.json"), {"jobs": []}, repo=REPO_SLUG
            ),
            [],
        )

    def test_the_row_records_the_run_attempt(self) -> None:
        self.assertEqual({row["run_attempt"] for row in pr_rows()}, {2})

    def test_a_run_without_an_attempt_is_attempt_one(self) -> None:
        run = fixture("run_pull_request.json")
        del run["attempt"]
        rows = load_ci_runs().build_rows(
            run, fixture("jobs_pull_request.json"), repo=REPO_SLUG
        )
        self.assertEqual({row["run_attempt"] for row in rows}, {1})

    def test_a_run_event_outside_the_enum_is_recorded_as_other(self) -> None:
        run = dict(fixture("run_pull_request.json"), event="pull_request_target")
        rows = load_ci_runs().build_rows(
            run, fixture("jobs_pull_request.json"), repo=REPO_SLUG
        )
        self.assertEqual({row["event"] for row in rows}, {"other"})

    def test_a_conclusion_outside_the_enum_is_recorded_as_unknown(self) -> None:
        jobs = fixture("jobs_pull_request.json")
        jobs["jobs"][0]["conclusion"] = "interrupted"
        rows = load_ci_runs().build_rows(
            fixture("run_pull_request.json"), jobs, repo=REPO_SLUG
        )
        self.assertEqual(row_for(rows, "test (1/8)")["conclusion"], "unknown")

    def test_a_job_that_has_not_finished_has_a_null_conclusion(self) -> None:
        self.assertIsNone(row_for(missing_rows(), "test (2/8)")["conclusion"])

    def test_the_row_carries_the_pull_request_number(self) -> None:
        self.assertEqual({row["pr_number"] for row in pr_rows()}, {42})

    def test_a_run_without_a_pull_request_number_has_null(self) -> None:
        self.assertIsNone(row_for(merge_rows(), "verify")["pr_number"])

    def test_a_repo_that_is_not_a_slug_is_refused(self) -> None:
        builder = load_ci_runs().build_rows
        for repo in ("", "mojomast", "mojomast/", "mojomast/ workflow", "https://github.com/mojomast/example"):
            with self.subTest(repo=repo):
                with self.assertRaises(ValueError):
                    builder(
                        fixture("run_pull_request.json"),
                        fixture("jobs_pull_request.json"),
                        repo=repo,
                    )

    def test_a_job_name_that_cannot_be_a_row_is_refused(self) -> None:
        builder = load_ci_runs().build_rows
        base = fixture("jobs_pull_request.json")
        for name in ("", None, "bad\nname"):
            jobs = deepcopy(base)
            jobs["jobs"][0]["name"] = name
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    builder(fixture("run_pull_request.json"), jobs, repo=REPO_SLUG)


class CliTests(unittest.TestCase):
    """The CLI reads the bundle from stdin and writes one JSONL row per job, offline."""

    def setUp(self) -> None:
        self.cli = OBS / "cli_ci_runs.py"
        self.env = {
            key: value for key, value in os.environ.items() if key != "PYTHONPATH"
        }

    def run_cli(self, payload: str, *, wrapper: Path | None = None):
        self.assertTrue(
            self.cli.is_file(),
            f"{self.cli} does not exist: the ci-runs CLI is missing",
        )
        argv = [sys.executable, str(self.cli)]
        if wrapper is not None:
            argv = [sys.executable, str(wrapper), str(self.cli)]
        return subprocess.run(
            argv,
            input=payload,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(REPO_ROOT),
            env=self.env,
            check=False,
        )

    @staticmethod
    def bundle() -> str:
        return json.dumps(
            {
                "repo": REPO_SLUG,
                "run": fixture("run_pull_request.json"),
                "jobs": fixture("jobs_pull_request.json"),
                "attempts": [fixture("attempt_1.json")],
            }
        )

    def test_the_cli_writes_one_json_line_per_job_from_stdin(self) -> None:
        result = self.run_cli(self.bundle())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.endswith("\n"))
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual(
            [row["job"] for row in rows], ["test (1/8)", "test (3/8)", "lint"]
        )
        self.assertTrue(row_for(rows, "test (3/8)")["flake"])
        expected = load_ci_runs().build_rows(
            fixture("run_pull_request.json"),
            fixture("jobs_pull_request.json"),
            repo=REPO_SLUG,
            attempts=[fixture("attempt_1.json")],
        )
        self.assertEqual(rows, expected)

    def test_the_cli_refuses_input_that_is_not_json(self) -> None:
        result = self.run_cli("{not json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.strip())

    def test_the_cli_refuses_a_bundle_without_a_run(self) -> None:
        result = self.run_cli(
            json.dumps({"repo": REPO_SLUG, "jobs": fixture("jobs_pull_request.json")})
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.strip())

    def test_the_cli_needs_no_network_and_no_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "blocked_cli.py"
            wrapper.write_text(WRAPPER_SOURCE, encoding="utf-8")
            result = self.run_cli(self.bundle(), wrapper=wrapper)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("used the network", result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 3)


class MergedSchemaTests(unittest.TestCase):
    """The merged schema is fixed: shard is an integer and no extra key is allowed."""

    def test_the_merged_schema_types_shard_as_an_integer_and_forbids_extra_properties(
        self,
    ) -> None:
        with (SCHEMAS / "ci-run.schema.json").open(encoding="utf-8") as handle:
            schema = json.load(handle)
        self.assertEqual(schema["properties"]["shard"]["type"], ["integer", "null"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(sorted(schema["properties"]), sorted(ROW_PROPERTIES))


class FixtureScrubTests(unittest.TestCase):
    """The mock payloads keep shapes, never identities."""

    def test_every_fixture_is_scrubbed_of_urls_hosts_emails_and_tokens(self) -> None:
        paths = sorted(FIXTURES.glob("*.json"))
        self.assertTrue(paths)
        for path in paths:
            raw = path.read_text(encoding="utf-8")
            with self.subTest(fixture=path.name):
                for token in (
                    "://",
                    "@",
                    "ghp_",
                    "ghs_",
                    "github_pat_",
                    "Bearer ",
                    "-----BEGIN",
                    "R_kgDO",
                    "U_kgDO",
                    "MDEyOl",
                ):
                    self.assertNotIn(token, raw)
                self.assertNotRegex(raw, r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
                self.assertNotRegex(raw, r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


if __name__ == "__main__":
    unittest.main()
