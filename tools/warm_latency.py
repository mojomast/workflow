"""Warm-latency harness (PERF-P9); schema rizzstack.warm-latency/1.

Reads and writes only explicitly named JSONL paths.  It never opens a socket,
never reads a default production path and never writes beside its input.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any, Iterable

SCHEMA = "rizzstack.warm-latency/1"

#: A duration or token count larger than this is a broken measurement rather
#: than a slow warm round.  (1e12 seconds is roughly 31,000 years.)
MAX_ABS = 1e12

#: Rounding residue allowance for the gateway-execution identity, in units in
#: the last place of the operands.  Binary floating point cannot represent
#: 0.1 + 0.2 exactly, so a residual of a few ulps is not a contradiction while
#: anything larger is.
ROUNDING = 8 * sys.float_info.epsilon

TOTAL_KEYS = (
    "client_wall_s",
    "gateway_span_s",
    "client_overhead_s",
    "queue_s",
    "init_s",
    "gateway_exec_s",
    "tool_s",
)


class RecordError(Exception):
    """A record contradicts the schema, a measurement or an identity."""


class MissingMeasurement(RecordError):
    """A required gateway or client measurement is absent; it is never zero."""


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _number(value: Any, field: str) -> float:
    if not _is_number(value):
        raise RecordError(f"{field} must be a number, got {type(value).__name__}")
    if isinstance(value, int) and abs(value) > MAX_ABS:
        # Compare the integer exactly, before float() can raise OverflowError on
        # a value far outside any real measurement.  Never format the value:
        # str() on an oversized integer can hit the same interpreter limit.
        raise RecordError(f"{field} is absurd: integer magnitude above {MAX_ABS:g}")
    number = float(value)
    if not math.isfinite(number):
        raise RecordError(f"{field} is not finite: {value!r}")
    if abs(number) > MAX_ABS:
        raise RecordError(f"{field} is absurd: {value!r}")
    return number


def _non_negative(value: Any, field: str) -> float:
    number = _number(value, field)
    if number < 0:
        raise RecordError(f"{field} must not be negative: {value!r}")
    return number


def _integer(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise RecordError(f"{field} must be an integer, got {value!r}")
    if value < 0:
        raise RecordError(f"{field} must not be negative: {value!r}")
    if value > MAX_ABS:
        raise RecordError(f"{field} is absurd: {value!r}")
    return value


def _member(body: dict[str, Any], key: str, field: str) -> Any:
    if key not in body:
        raise MissingMeasurement(f"missing {field}")
    return body[key]


def _object(body: dict[str, Any], key: str, field: str) -> dict[str, Any]:
    value = _member(body, key, field)
    if not isinstance(value, dict):
        raise RecordError(f"{field} must be an object")
    return value


def _epsilon(*values: float) -> float:
    return ROUNDING * max(1.0, *(abs(value) for value in values))


def _check_timings(wall: float, span: float, queue: float, init: float) -> None:
    """Refuse contradictory timings while tolerating float rounding residue.

    The overhead identity is compared exactly: a gateway span above the
    client's own wall is always a contradiction, however close.  Only the
    queue/init subtraction, which is genuinely arithmetic, gets an allowance of
    a few ulps.  Both identities are checked at parse time, so a refused round
    is named by its JSONL line before it can be loaded or appended.
    """
    if span > wall:
        raise RecordError(
            "negative client overhead: client wall is less than the gateway span"
        )
    if queue + init > span + _epsilon(span, queue, init):
        raise RecordError(
            "negative gateway execution: queue plus init exceeds the gateway span"
        )


def _validate(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise RecordError("record must be a JSON object")
    schema = body.get("schema")
    if schema != SCHEMA:
        raise RecordError(f"unsupported schema {schema!r}; expected {SCHEMA!r}")

    round_number = body.get("round")
    if not isinstance(round_number, int) or isinstance(round_number, bool):
        raise RecordError(f"round must be an integer, got {round_number!r}")

    client = _object(body, "client", "client block")
    gateway = _object(body, "gateway", "gateway block")
    tokens = _object(body, "tokens", "tokens block")

    _non_negative(_member(client, "startup_s", "client.startup_s"), "client.startup_s")
    wall = _non_negative(_member(client, "wall_s", "client.wall_s"), "client.wall_s")
    queue = _non_negative(_member(gateway, "queue_s", "gateway.queue_s"), "gateway.queue_s")
    init = _non_negative(_member(gateway, "init_s", "gateway.init_s"), "gateway.init_s")
    span = _non_negative(_member(gateway, "span_s", "gateway.span_s"), "gateway.span_s")
    _non_negative(_member(body, "tool_s", "tool_s"), "tool_s")
    _check_timings(wall, span, queue, init)

    input_tokens = _integer(_member(tokens, "input", "tokens.input"), "tokens.input")
    _integer(_member(tokens, "output", "tokens.output"), "tokens.output")
    cached = _integer(
        _member(tokens, "cached_input", "tokens.cached_input"), "tokens.cached_input"
    )
    if cached > input_tokens:
        raise RecordError(
            "cache share above one: cached_input exceeds input"
        )
    return body


def parse_record(obj: Any) -> dict[str, Any]:
    """Validate one record and return it unchanged."""
    return _validate(obj)


def _metrics(record: dict[str, Any]) -> dict[str, float]:
    body = _validate(record)
    client = body["client"]
    gateway = body["gateway"]
    tokens = body["tokens"]

    wall = _number(client["wall_s"], "client.wall_s")
    span = _number(gateway["span_s"], "gateway.span_s")
    queue = _number(gateway["queue_s"], "gateway.queue_s")
    init = _number(gateway["init_s"], "gateway.init_s")
    tool = _number(body["tool_s"], "tool_s")

    # _validate has already refused contradictory timings; clamp the float
    # residue of an exact identity (for example 0.3 - 0.1 - 0.2) to zero.
    overhead = max(wall - span, 0.0)
    execution = max(span - queue - init, 0.0)

    input_tokens = int(tokens["input"])
    cached = int(tokens["cached_input"])
    cache_share = (cached / input_tokens) if input_tokens else 0.0
    if cache_share > 1.0:
        raise RecordError("cache share above one: cached_input exceeds input")

    return {
        "client_wall_s": wall,
        "gateway_span_s": span,
        "client_overhead_s": overhead,
        "queue_s": queue,
        "init_s": init,
        "gateway_exec_s": execution,
        "tool_s": tool,
        "cache_share": cache_share,
    }


def round_metrics(record: Any) -> dict[str, float]:
    """Compute the metrics of one round from its record."""
    return _metrics(record)


def summarize(records: Iterable[Any]) -> dict[str, Any]:
    """Summarize records, keeping every total equal to the sum of its rounds."""
    metrics: list[dict[str, float]] = []
    tokens = {"input": 0, "output": 0, "cached_input": 0}

    for record in records:
        body = _validate(record)
        metrics.append(_metrics(body))
        tokens["input"] += int(body["tokens"]["input"])
        tokens["output"] += int(body["tokens"]["output"])
        tokens["cached_input"] += int(body["tokens"]["cached_input"])

    summary: dict[str, Any] = {"schema": SCHEMA, "rounds": len(metrics)}
    for key in TOTAL_KEYS:
        summary[key] = sum(metric[key] for metric in metrics)
    summary["tokens"] = tokens
    summary["cache_share"] = (
        tokens["cached_input"] / tokens["input"] if tokens["input"] else 0.0
    )
    return summary


def _record_from_line(number: int, raw: bytes) -> dict[str, Any] | None:
    """Decode and validate one physical JSONL line, naming it on refusal."""
    try:
        line = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RecordError(f"line {number}: not valid UTF-8") from None
    if not line.strip():
        return None
    try:
        body = json.loads(line)
    except json.JSONDecodeError as exc:
        raise RecordError(f"line {number}: invalid JSON: {exc.msg}") from exc
    except (ValueError, RecursionError) as exc:
        # An integer literal over the interpreter's digit limit, or nesting
        # deeper than the recursion limit, is a refused record with a line
        # number rather than a traceback.
        raise RecordError(f"line {number}: refused JSON: {type(exc).__name__}") from exc
    try:
        return parse_record(body)
    except MissingMeasurement as exc:
        raise MissingMeasurement(f"line {number}: {exc}") from exc
    except RecordError as exc:
        raise RecordError(f"line {number}: {exc}") from exc


def load(path: Any) -> list[dict[str, Any]]:
    """Load non-blank JSONL records, naming the line of a malformed record."""
    records: list[dict[str, Any]] = []
    try:
        handle = open(path, "rb")
    except OSError as exc:
        raise RecordError(f"cannot read {path}: {exc}") from exc

    with handle:
        try:
            for number, raw in enumerate(handle, start=1):
                record = _record_from_line(number, raw)
                if record is not None:
                    records.append(record)
        except OSError as exc:
            raise RecordError(f"cannot read {path}: {exc}") from exc
    return records


def summarize_file(path: Any) -> dict[str, Any]:
    """Summarize a JSONL file without writing anything."""
    return summarize(load(path))


def _ends_with_newline(path: Any) -> bool:
    """True when the file is absent, empty, or its last byte ends a line."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            if not handle.tell():
                return True
            handle.seek(-1, 2)
            return handle.read(1) == b"\n"
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise RecordError(f"cannot read {path}: {exc}") from exc


def append_record(path: Any, record: Any) -> None:
    """Append one validated record to an explicitly named output path.

    A file whose last record lacks a trailing newline would otherwise receive a
    second JSON object on the same line and become unreadable, so a boundary is
    written first.
    """
    body = parse_record(record)
    line = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    separator = "" if _ends_with_newline(path) else "\n"
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(separator + line + "\n")
    except OSError as exc:
        raise RecordError(f"cannot write {path}: {exc}") from exc


def dumps_summary(summary: dict[str, Any]) -> str:
    """Render a summary as exactly one JSON line."""
    return json.dumps(summary, sort_keys=True, separators=(",", ":"), allow_nan=False)


def main(argv: list[str] | None = None) -> int:
    """Print one summary line and return 0, or print the reason and return 2."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("expected exactly one ROUNDS_JSONL path")
        return 2
    try:
        summary = summarize_file(args[0])
    except RecordError as exc:
        print(str(exc))
        return 2
    print(dumps_summary(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
