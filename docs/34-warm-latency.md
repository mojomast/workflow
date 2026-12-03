# Warm latency

Warm latency is measured, not guessed. The harness in
[`tools/warm_latency.py`](../tools/warm_latency.py) records one line per warm
round as `rizzstack.warm-latency/1`, then reports client overhead, gateway
execution, queue and init time, tool time, token totals and cache share. It is a
local batch tool: it never runs in CI against a live gateway.

## Record schema

```json
{
  "schema": "rizzstack.warm-latency/1",
  "round": 1,
  "client": { "startup_s": 0.40, "wall_s": 3.10 },
  "gateway": { "queue_s": 0.30, "init_s": 0.05, "span_s": 2.40 },
  "tokens": { "input": 1000, "output": 200, "cached_input": 900 },
  "tool_s": 0.35
}
```

| Field | Meaning |
|---|---|
| `round` | The warm round number, an integer |
| `client.startup_s` | Client startup before the round, reported apart from the round |
| `client.wall_s` | The client's own wall time for the round |
| `gateway.queue_s` | Time spent queued before gateway work began |
| `gateway.init_s` | Gateway initialization time |
| `gateway.span_s` | The gateway's whole span for the round |
| `tokens.input` | Input tokens |
| `tokens.output` | Output tokens |
| `tokens.cached_input` | Input tokens served from cache |
| `tool_s` | Tool time, kept apart from gateway time |

Blank JSONL lines are skipped; every other line must be a complete record.

## Overhead identity

Each round reports:

- client overhead = `client.wall_s - gateway.span_s`;
- gateway execution = `gateway.span_s - gateway.queue_s - gateway.init_s`;
- cache share = `tokens.cached_input / tokens.input`, or `0` when input is zero.

Queue, init and tool time are reported separately and are never folded into
gateway execution. The summary sums every per-round metric, so its totals equal
the sum of the rounds it loaded; token totals are summed per direction and the
summary cache share is total cached input over total input.

A negative client overhead is refused rather than clamped: the two clocks
disagree, so the round is unusable. A cache share above one is refused for the
same reason. An unknown schema, a non-integer round, and a non-finite or absurd
number (NaN, Infinity, `1e400`) are also refused.

## Why a missing measurement is an error

A missing gateway block, gateway span or client wall is `MissingMeasurement`,
never zero. Reporting an absent measurement as zero would turn "we did not
measure this" into a fast-looking round and hide the break in the harness. For
the same reason the CLI exits `2` with the reason instead of printing a summary
that silently omits a phase.

## CLI

```bash
python3 tools/warm_latency.py rounds.jsonl
```

The command prints exactly one JSON summary line and exits `0` on success,
including an empty run. A malformed line exits `2` and names its line number; an
unknown schema exits `2` and names the schema. The harness opens no socket and
writes nothing unless an explicit output path is given to `append_record`.
