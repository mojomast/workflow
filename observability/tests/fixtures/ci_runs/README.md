# Mock `gh` payloads for ci.run/v1 rows

Hand-built, not recorded: each file keeps the keys `gh run view --json` returns
and replaces every value that could identify a repository, person, host, runner
or GitHub object with the string `scrubbed`. No URLs, hostnames, e-mail
addresses, node ids, bodies or tokens are kept.

| File | Shape |
| --- | --- |
| `run_pull_request.json` | `gh run view --json` for a `pull_request` run, attempt 2 of 2 |
| `jobs_pull_request.json` | `gh run view --json jobs` for the same attempt (two shards and a lint job) |
| `attempt_1.json` | the earlier attempt of the same run and sha: `test (3/8)` failed, then passed on attempt 2 |
| `run_merge_group.json` | `gh run view --json` for a `merge_group` run (queued 20:10:00Z, started 20:11:30Z) |
| `jobs_merge_group.json` | `gh run view --json jobs` for the merge-queue run |
| `run_failed_only.json` | one attempt that failed and never passed |
| `jobs_failed_only.json` | the single failing job of that run |
| `run_missing_timestamps.json` | a queued run: one job with `createdAt` only, one running, one with no timestamps |
| `jobs_missing_timestamps.json` | the three jobs of that run |

The repository slug used in the rows is `mojomast/example`, the same placeholder
the merged `observability/examples/ci-run.json` uses.
