"""RED contract tests for tools/warm_latency.py (PERF-P9).

The warm-latency harness exists so a warm round is *measured*, not guessed: it
separates client startup from gateway execution, records the queue and init
phases apart from work, keeps token and cache accounting, and writes JSONL that
reproduces the summary later. These tests pin the contract:

- client wall minus the gateway span is the client's own overhead, per round and
  in total;
- queue and init are reported separately and are not part of gateway execution;
- a missing gateway or client measurement is an error, never a zero;
- cache share is cached input over input tokens, zero when there is no input, and
  a cache share above one is a contradiction;
- rounds, totals and cache share are reproducible from the stored records;
- the harness never touches the network and never writes beside its input;
- the CLI prints one JSON line and exits 0, or exits 2 on a refused record.

Everything here is hermetic: temporary directories, explicit paths, no live
gateway, no home-directory paths, no network.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "rizzstack.warm-latency/1"


def load_module() -> Any:
    path = ROOT / "tools" / "warm_latency.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("warm_latency", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GOOD = {
    "schema": SCHEMA,
    "round": 1,
    "client": {"startup_s": 0.40, "wall_s": 3.10},
    "gateway": {"queue_s": 0.30, "init_s": 0.05, "span_s": 2.40},
    "tokens": {"input": 1000, "output": 200, "cached_input": 900},
    "tool_s": 0.35,
}


def record(**overrides: Any) -> dict:
    body = json.loads(json.dumps(GOOD))
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(body.get(key), dict):
            body[key].update(value)
        else:
            body[key] = value
    return body


class WarmBase(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module()
        if self.module is None:
            self.fail("tools/warm_latency.py is missing")

    def write_jsonl(self, rows: list[Any], text: str | None = None) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="warm-"))
        path = directory / "rounds.jsonl"
        if text is not None:
            path.write_text(text, encoding="utf-8")
        else:
            path.write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
        return path

    def run_cli(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.module.main(argv)
        return code, out.getvalue()


class ParseTest(WarmBase):
    def test_a_record_round_trips_through_jsonl(self) -> None:
        path = self.write_jsonl([record(), record(round=2)])
        loaded = self.module.load(path)
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[0]["schema"], SCHEMA)
        self.assertEqual(loaded[0]["client"]["wall_s"], 3.10)
        self.assertEqual(loaded[1]["round"], 2)

    def test_blank_lines_are_skipped(self) -> None:
        text = "\n" + json.dumps(record()) + "\n\n   \n"
        path = self.write_jsonl([], text=text)
        self.assertEqual(len(self.module.load(path)), 1)

    def test_a_malformed_line_names_its_line_number(self) -> None:
        text = json.dumps(record()) + "\n{not json}\n"
        path = self.write_jsonl([], text=text)
        with self.assertRaises(self.module.RecordError) as caught:
            self.module.load(path)
        self.assertIn("line 2", str(caught.exception))

    def test_an_unknown_schema_is_refused(self) -> None:
        with self.assertRaises(self.module.RecordError):
            self.module.parse_record(record(schema="rizzstack.warm-latency/0"))


class OverheadTest(WarmBase):
    def test_client_overhead_is_wall_minus_gateway_span(self) -> None:
        metrics = self.module.round_metrics(self.module.parse_record(record()))
        self.assertAlmostEqual(metrics["client_overhead_s"], 0.70, delta=1e-9)

    def test_queue_and_init_are_reported_separately(self) -> None:
        metrics = self.module.round_metrics(self.module.parse_record(record()))
        self.assertAlmostEqual(metrics["queue_s"], 0.30, delta=1e-9)
        self.assertAlmostEqual(metrics["init_s"], 0.05, delta=1e-9)

    def test_gateway_execution_excludes_queue_and_init(self) -> None:
        metrics = self.module.round_metrics(self.module.parse_record(record()))
        self.assertAlmostEqual(metrics["gateway_exec_s"], 2.05, delta=1e-9)

    def test_tool_time_is_reported_apart_from_gateway_time(self) -> None:
        metrics = self.module.round_metrics(self.module.parse_record(record()))
        self.assertAlmostEqual(metrics["tool_s"], 0.35, delta=1e-9)
        self.assertAlmostEqual(metrics["gateway_span_s"], 2.40, delta=1e-9)

    def test_a_negative_overhead_is_refused(self) -> None:
        # A round whose gateway span exceeds the client's own wall is not a
        # rounding artefact; it means the two clocks disagree and the round is
        # unusable. Silently clamping it to zero would hide a broken measurement.
        with self.assertRaises(self.module.RecordError):
            self.module.round_metrics(
                self.module.parse_record(record(client={"wall_s": 1.00}))
            )


class MissingDataTest(WarmBase):
    def test_a_missing_gateway_block_is_an_error_not_zero(self) -> None:
        body = record()
        body.pop("gateway")
        with self.assertRaises(self.module.MissingMeasurement):
            self.module.round_metrics(body)

    def test_a_missing_span_is_an_error_even_with_other_gateway_fields(self) -> None:
        body = record(gateway={"queue_s": 0.30, "init_s": 0.05})
        body["gateway"].pop("span_s")
        with self.assertRaises(self.module.MissingMeasurement):
            self.module.round_metrics(body)

    def test_a_missing_client_wall_is_an_error(self) -> None:
        body = record(client={"startup_s": 0.40})
        body["client"].pop("wall_s")
        with self.assertRaises(self.module.MissingMeasurement):
            self.module.round_metrics(body)

    def test_a_missing_measurement_in_the_file_fails_the_summary(self) -> None:
        body = record()
        body.pop("gateway")
        path = self.write_jsonl([body])
        with self.assertRaises(self.module.MissingMeasurement):
            self.module.summarize_file(path)


class TokenTest(WarmBase):
    def test_token_totals_are_summed_per_direction(self) -> None:
        summary = self.module.summarize(
            [self.module.parse_record(record()), self.module.parse_record(record(round=2))]
        )
        self.assertEqual(summary["tokens"], {"input": 2000, "output": 400, "cached_input": 1800})

    def test_cache_share_is_cached_over_input(self) -> None:
        summary = self.module.summarize([self.module.parse_record(record())])
        self.assertAlmostEqual(summary["cache_share"], 0.90, delta=1e-9)

    def test_a_single_round_reports_its_own_cache_share(self) -> None:
        # The per-round figure is what an operator reads when one round is slow;
        # a summary that is right while every round is wrong is not a measurement.
        metrics = self.module.round_metrics(self.module.parse_record(record()))
        self.assertAlmostEqual(metrics["cache_share"], 0.90, delta=1e-9)

    def test_cache_share_is_zero_when_there_are_no_input_tokens(self) -> None:
        summary = self.module.summarize(
            [
                self.module.parse_record(
                    record(tokens={"input": 0, "cached_input": 0})
                )
            ]
        )
        self.assertEqual(summary["cache_share"], 0.0)

    def test_cache_share_above_one_is_refused(self) -> None:
        with self.assertRaises(self.module.RecordError):
            self.module.round_metrics(
                self.module.parse_record(
                    record(tokens={"input": 100, "cached_input": 150})
                )
            )


class SummaryTest(WarmBase):
    def test_rounds_count_records_not_lines(self) -> None:
        path = self.write_jsonl(
            [record(), record(round=2)], text=None
        )
        text = path.read_text(encoding="utf-8") + "\n\n"
        path.write_text(text, encoding="utf-8")
        summary = self.module.summarize_file(path)
        self.assertEqual(summary["rounds"], 2)

    def test_totals_equal_the_sum_of_round_metrics(self) -> None:
        rows = [record(), record(round=2, gateway={"queue_s": 0.10, "span_s": 2.00})]
        metrics = [self.module.round_metrics(r) for r in rows]
        summary = self.module.summarize(rows)
        for key in ("client_wall_s", "gateway_span_s", "client_overhead_s",
                    "queue_s", "init_s", "gateway_exec_s", "tool_s"):
            self.assertAlmostEqual(
                summary[key], sum(m[key] for m in metrics), delta=1e-9, msg=key
            )

    def test_the_summary_is_reproducible_from_the_stored_records(self) -> None:
        rows = [record(), record(round=2)]
        first = self.module.dumps_summary(self.module.summarize(rows))
        path = self.write_jsonl(rows)
        second = self.module.dumps_summary(self.module.summarize_file(path))
        self.assertEqual(first, second)
        self.assertEqual(len(first.splitlines()), 1)

    def test_an_empty_run_is_reported_not_crashed(self) -> None:
        summary = self.module.summarize([])
        self.assertEqual(summary["rounds"], 0)
        self.assertEqual(summary["cache_share"], 0.0)


class CliTest(WarmBase):
    def test_cli_prints_one_json_line_and_exits_zero(self) -> None:
        path = self.write_jsonl([record()])
        code, out = self.run_cli([str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        parsed = json.loads(out)
        self.assertEqual(parsed["rounds"], 1)
        self.assertAlmostEqual(parsed["client_overhead_s"], 0.70, delta=1e-9)

    def test_cli_exits_two_on_missing_gateway_data(self) -> None:
        body = record()
        body.pop("gateway")
        path = self.write_jsonl([body])
        code, out = self.run_cli([str(path)])
        self.assertEqual(code, 2)
        self.assertIn("missing", out.lower())

    def test_cli_exits_two_on_a_malformed_line(self) -> None:
        path = self.write_jsonl([], text="{oops}\n")
        code, out = self.run_cli([str(path)])
        self.assertEqual(code, 2)
        self.assertIn("line 1", out)


class NoSideEffectTest(WarmBase):
    def test_the_harness_opens_no_socket(self) -> None:
        path = self.write_jsonl([record()])
        with mock.patch("socket.socket", side_effect=AssertionError("network")), \
                mock.patch("socket.create_connection", side_effect=AssertionError("network")):
            summary = self.module.summarize_file(path)
        self.assertEqual(summary["rounds"], 1)

    def test_the_harness_writes_nothing_beside_its_input(self) -> None:
        path = self.write_jsonl([record()])
        before = sorted(os.listdir(path.parent))
        self.module.summarize_file(path)
        self.assertEqual(sorted(os.listdir(path.parent)), before)

    def test_an_explicit_output_path_is_the_only_write(self) -> None:
        # The harness may append its own record to an explicit path, but a write
        # anywhere else (the input's directory, a default production path) is a
        # mutation of something the harness does not own.
        path = self.write_jsonl([record()])
        out = path.parent / "collected.jsonl"
        self.module.append_record(out, record(round=2))
        self.assertEqual(len(self.module.load(out)), 1)
        self.assertEqual(len(path.read_text(encoding="utf-8").strip().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
