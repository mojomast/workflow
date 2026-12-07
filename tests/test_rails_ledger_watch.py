"""RED tests for the rails-ledger monitor section (slice LEDGER-WATCH).

The owner keeps the raw audit and wants a monitor on the observability
snapshot: one ``rails_ledger`` section carrying the ledger's on-disk size,
canonical and origin row counts, the import cursor and its stored origin
head, how long the last successful import is behind, the last successful
import per source, and explicit degraded entries for the thresholds and for
ingest failures. A missing or unreadable ledger is a degraded, null-valued
section - never a silent zero.

Every test builds its own SQLite ledger in ``tmp_path`` with the tables the
Rails ledger actually writes (``event_rows``, ``imported_origin_rows``,
``import_receipts``, ``import_cursors``); no recorded binary fixture is
used. Envelope payloads are synthetic and scrubbed: no URLs, hosts, names,
emails or node ids.

At RED the builder module and the collector wiring do not exist, so the
tests that need them fail; the two tests that pin the optional-wiring
invariant (no ledger path, no section) already pass and are split into the
contract's regression AC.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "observability"))

from validate import Validator  # noqa: E402

FIXED_NOW = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc)
RAILS_LEDGER_MODULE = ROOT / "contrib" / "rizzstack-observability" / "rails_ledger.py"

GIB = 1024**3
THREE_GIB = 3 * GIB
TWO_MILLION = 2_000_000
ONE_HOUR = 3600


def load_collector_module():
    spec = importlib.util.spec_from_file_location(
        "rizzstack_obs_collector_ledger_watch",
        ROOT / "contrib" / "rizzstack-observability" / "collector.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load_collector_module()
VALIDATOR = Validator(ROOT / "observability" / "schemas")


def validated(doc) -> None:
    VALIDATOR.validate(doc, VALIDATOR.load("snapshot.schema.json"))


def iso(seconds_before_now: int) -> str:
    return (FIXED_NOW - timedelta(seconds=seconds_before_now)).strftime("%Y-%m-%dT%H:%M:%SZ")


def rails_ledger_module():
    """Load the builder by path; a missing module is a RED failure per test."""
    if not RAILS_LEDGER_MODULE.exists():
        pytest.fail(
            "contrib/rizzstack-observability/rails_ledger.py does not exist yet (RED): "
            "the rails-ledger builder is not implemented"
        )
    spec = importlib.util.spec_from_file_location(
        "rizzstack_rails_ledger_watch", RAILS_LEDGER_MODULE
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The real ledger's append-only store plus its mutable cursor projections.
LEDGER_SCHEMA = """
CREATE TABLE event_rows (
    ingest_seq INTEGER PRIMARY KEY,
    chain_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL UNIQUE,
    envelope_json TEXT NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE(chain_id, seq)
);
CREATE TABLE imported_origin_rows (
    chain_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    origin_hash TEXT NOT NULL,
    origin_bytes TEXT NOT NULL,
    PRIMARY KEY(chain_id, seq)
);
CREATE TABLE import_receipts (
    receipt_seq INTEGER PRIMARY KEY,
    chain_id TEXT NOT NULL,
    through_seq INTEGER NOT NULL,
    head_hash TEXT NOT NULL,
    origin_count INTEGER NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE TABLE import_cursors (
    chain_id TEXT PRIMARY KEY,
    next_seq INTEGER NOT NULL,
    state TEXT NOT NULL,
    head_hash TEXT
);
"""


def envelope(chain: str, seq: int) -> str:
    """A synthetic, scrubbed Rails envelope: no host, URL, name or token."""
    return json.dumps(
        {
            "schema": "rizzstack.rails/1",
            "chain_id": chain,
            "seq": seq,
            "event_id": f"{chain}:{seq}",
            "kind": "lane.open",
            "scope": {"lane": "lane-test"},
            "payload": {},
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def write_ledger(
    path: Path,
    *,
    events: int = 0,
    origins=(),
    receipts=(),
    cursors=(),
) -> Path:
    """Create a ledger with the tables the real writer creates.

    ``origins`` are (chain, seq) pairs, ``receipts`` are
    (chain, through_seq, imported_at) and ``cursors`` are
    (chain, next_seq, state) triples.
    """
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(LEDGER_SCHEMA)
        for index in range(1, events + 1):
            connection.execute(
                "INSERT INTO event_rows"
                " (ingest_seq, chain_id, seq, event_id, envelope_json, kind)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (index, "local", index, f"local:{index}", envelope("local", index), "lane.open"),
            )
        for chain, seq in origins:
            connection.execute(
                "INSERT INTO imported_origin_rows"
                " (chain_id, seq, event_id, origin_hash, origin_bytes)"
                " VALUES (?, ?, ?, ?, ?)",
                (chain, seq, f"{chain}:{seq}", "a" * 64, envelope(chain, seq)),
            )
        for chain, through_seq, imported_at in receipts:
            connection.execute(
                "INSERT INTO import_receipts"
                " (chain_id, through_seq, head_hash, origin_count, imported_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (chain, through_seq, "b" * 64, through_seq, imported_at),
            )
        for chain, next_seq, state in cursors:
            connection.execute(
                "INSERT INTO import_cursors (chain_id, next_seq, state, head_hash)"
                " VALUES (?, ?, ?, ?)",
                (chain, next_seq, state, "c" * 64),
            )
        connection.commit()
    finally:
        connection.close()
    return path


def healthy_ledger(tmp_path: Path) -> Path:
    """Two sources, both imported recently; 5 canonical and 6 origin rows."""
    return write_ledger(
        tmp_path / "rails.sqlite3",
        events=5,
        origins=[
            ("bundlebees", 1),
            ("bundlebees", 2),
            ("bundlebees", 3),
            ("bundlebees", 4),
            ("hyvv", 1),
            ("hyvv", 2),
        ],
        receipts=[("bundlebees", 4, iso(60)), ("hyvv", 2, iso(120))],
        cursors=[("bundlebees", 5, "live"), ("hyvv", 3, "live")],
    )


def mixed_section(tmp_path: Path):
    """bundlebees imported exactly an hour ago; hyvv never imported."""
    ledger = write_ledger(
        tmp_path / "mixed.sqlite3",
        origins=[("bundlebees", seq) for seq in (1, 2, 3)] + [("hyvv", seq) for seq in (1, 2, 3, 4, 5)],
        receipts=[("bundlebees", 3, iso(ONE_HOUR))],
        cursors=[("bundlebees", 4, "live"), ("hyvv", 6, "live")],
    )
    return build_section(ledger, now=FIXED_NOW)


def build_section(path, **kwargs):
    return rails_ledger_module().build_rails_ledger_section(path, **kwargs)


def threshold_degraded(**kwargs):
    return rails_ledger_module().threshold_degraded(**kwargs)


def snapshot_collector(**overrides):
    defaults = dict(
        fleet_runner=lambda argv: (1, "", ""),
        gh_runner=lambda argv: (1, "", ""),
        now_fn=lambda: FIXED_NOW,
        stale_after_s=1800,
    )
    defaults.update(overrides)
    return collector.Collector(**defaults)


# ------------------------------------------------------------------ AC-001


class TestBuilderFacts:
    def test_a_readable_ledger_reports_its_bytes_and_row_counts(self, tmp_path: Path) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(ledger, now=FIXED_NOW)
        assert section["db_bytes"] == ledger.stat().st_size
        assert section["canonical_rows"] == 5
        assert section["origin_rows"] == 6

    def test_the_cursor_and_head_belong_to_the_least_recently_imported_source(
        self, tmp_path: Path
    ) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(ledger, now=FIXED_NOW)
        # hyvv last imported 120 s ago, bundlebees 60 s ago: the summary is
        # the worst source, and its cursor is the next origin seq to import.
        assert section["cursor"] == 3
        assert section["head_seq"] == 2
        assert section["lag_seconds"] == 120

    def test_each_source_reports_its_own_cursor_head_and_last_import(
        self, tmp_path: Path
    ) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(ledger, now=FIXED_NOW)
        sources = {row["source"]: row for row in section["sources"]}
        assert set(sources) == {"bundlebees", "hyvv"}
        assert sources["bundlebees"] == {
            "source": "bundlebees",
            "state": "live",
            "cursor": 5,
            "head_seq": 4,
            "lag_seconds": 60,
            "last_import_at": iso(60),
            "last_import_seq": 4,
        }
        assert sources["hyvv"]["cursor"] == 3
        assert sources["hyvv"]["head_seq"] == 2
        assert sources["hyvv"]["last_import_at"] == iso(120)
        assert sources["hyvv"]["last_import_seq"] == 2
        # Sources are listed deterministically.
        assert [row["source"] for row in section["sources"]] == ["bundlebees", "hyvv"]

    def test_an_empty_ledger_is_a_measured_zero_and_an_unknown_cursor_is_null(
        self, tmp_path: Path
    ) -> None:
        ledger = write_ledger(tmp_path / "empty.sqlite3")
        section = build_section(ledger, now=FIXED_NOW)
        assert section["canonical_rows"] == 0
        assert section["origin_rows"] == 0
        assert section["cursor"] is None
        assert section["head_seq"] is None
        assert section["lag_seconds"] is None
        assert section["sources"] == []
        assert section["degraded"] == []
        assert section["status"] == "live"

    def test_a_source_without_a_receipt_has_null_import_facts_not_zero(
        self, tmp_path: Path
    ) -> None:
        ledger = write_ledger(
            tmp_path / "unimported.sqlite3", cursors=[("bundlebees", 1, "live")]
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["cursor"] == 1
        assert section["head_seq"] is None
        assert section["lag_seconds"] is None
        (source,) = section["sources"]
        assert source["last_import_at"] is None
        assert source["last_import_seq"] is None
        assert source["lag_seconds"] is None

    def test_an_unimported_source_keeps_null_import_facts_beside_an_imported_one(
        self, tmp_path: Path
    ) -> None:
        sources = {row["source"]: row for row in mixed_section(tmp_path)["sources"]}
        assert set(sources) == {"bundlebees", "hyvv"}
        # bundlebees has a receipt; hyvv was never imported and owns no receipt.
        assert (sources["bundlebees"]["last_import_at"], sources["bundlebees"]["last_import_seq"],
                sources["bundlebees"]["lag_seconds"]) == (iso(ONE_HOUR), 3, ONE_HOUR)
        assert (sources["hyvv"]["last_import_at"], sources["hyvv"]["last_import_seq"],
                sources["hyvv"]["lag_seconds"]) == (None, None, None)

    def test_an_unimported_source_is_the_least_recent_beside_an_imported_one(
        self, tmp_path: Path
    ) -> None:
        section = mixed_section(tmp_path)
        sources = {row["source"]: row for row in section["sources"]}
        # No receipt is less recent than any receipt, so the summary describes
        # hyvv: its import facts are null, never zero, and its cursor and head
        # are the ones in the summary.
        summary = (section["cursor"], section["head_seq"], section["lag_seconds"])
        assert summary == (sources["hyvv"]["cursor"], sources["hyvv"]["head_seq"], None)
        assert summary == (6, 5, None)
        assert (section["cursor"], section["head_seq"]) != (
            sources["bundlebees"]["cursor"], sources["bundlebees"]["head_seq"])

    def test_the_newest_receipt_per_source_is_the_last_successful_import(
        self, tmp_path: Path
    ) -> None:
        ledger = write_ledger(
            tmp_path / "receipts.sqlite3",
            origins=[("bundlebees", 1), ("bundlebees", 2), ("bundlebees", 3)],
            receipts=[("bundlebees", 2, iso(300)), ("bundlebees", 3, iso(30))],
            cursors=[("bundlebees", 4, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        (source,) = section["sources"]
        assert source["last_import_at"] == iso(30)
        assert source["last_import_seq"] == 3
        assert source["lag_seconds"] == 30
        assert section["lag_seconds"] == 30


# ------------------------------------------------------------------ AC-002


class TestThresholds:
    def test_the_size_threshold_is_exclusive_at_three_gib(self) -> None:
        module = rails_ledger_module()
        assert module.LEDGER_MAX_DB_BYTES == THREE_GIB
        assert threshold_degraded(
            db_bytes=THREE_GIB, canonical_rows=0, lag_seconds=0
        ) == []
        reasons = [
            entry["reason"]
            for entry in threshold_degraded(
                db_bytes=THREE_GIB + 1, canonical_rows=0, lag_seconds=0
            )
        ]
        assert reasons == ["ledger_size"]

    def test_the_row_threshold_is_exclusive_at_two_million(self) -> None:
        module = rails_ledger_module()
        assert module.LEDGER_MAX_CANONICAL_ROWS == TWO_MILLION
        assert threshold_degraded(
            db_bytes=0, canonical_rows=TWO_MILLION, lag_seconds=0
        ) == []
        reasons = [
            entry["reason"]
            for entry in threshold_degraded(
                db_bytes=0, canonical_rows=TWO_MILLION + 1, lag_seconds=0
            )
        ]
        assert reasons == ["ledger_rows"]

    def test_the_lag_threshold_is_exclusive_at_one_hour(self) -> None:
        module = rails_ledger_module()
        assert module.LEDGER_MAX_LAG_SECONDS == ONE_HOUR
        assert threshold_degraded(
            db_bytes=0, canonical_rows=0, lag_seconds=ONE_HOUR
        ) == []
        reasons = [
            entry["reason"]
            for entry in threshold_degraded(
                db_bytes=0, canonical_rows=0, lag_seconds=ONE_HOUR + 1
            )
        ]
        assert reasons == ["ledger_lag"]

    def test_every_exceeded_threshold_is_reported_in_a_fixed_order(self) -> None:
        entries = threshold_degraded(
            db_bytes=THREE_GIB + 1,
            canonical_rows=TWO_MILLION + 1,
            lag_seconds=ONE_HOUR + 1,
        )
        assert [entry["reason"] for entry in entries] == [
            "ledger_size",
            "ledger_rows",
            "ledger_lag",
        ]
        assert all(isinstance(entry["detail"], str) and entry["detail"] for entry in entries)

    def test_unknown_measurements_are_never_over_a_threshold(self) -> None:
        assert threshold_degraded(
            db_bytes=None, canonical_rows=None, lag_seconds=None
        ) == []
        assert [entry["reason"] for entry in threshold_degraded(
            db_bytes=None, canonical_rows=TWO_MILLION + 1, lag_seconds=None
        )] == ["ledger_rows"]

    def test_the_builder_degrades_a_ledger_older_than_an_hour(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "stale.sqlite3",
            events=1,
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", 1, iso(ONE_HOUR + 1))],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["lag_seconds"] == ONE_HOUR + 1
        assert section["status"] == "degraded"
        assert [entry["reason"] for entry in section["degraded"]] == ["ledger_lag"]


# ------------------------------------------------------------------ AC-003


class TestIngestFailures:
    def test_an_ingest_exit_3_is_degraded_and_names_the_source(self, tmp_path: Path) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(
            ledger, now=FIXED_NOW, ingest={"source": "bundlebees", "exit_code": 3}
        )
        assert section["status"] == "degraded"
        assert [entry["reason"] for entry in section["degraded"]] == [
            "ledger_ingest_exit_3"
        ]
        assert "bundlebees" in section["degraded"][0]["detail"]

    def test_a_bundlebees_source_gap_is_degraded_and_names_the_source(
        self, tmp_path: Path
    ) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(
            ledger, now=FIXED_NOW, ingest={"source": "bundlebees", "error_code": "source_gap"}
        )
        assert section["status"] == "degraded"
        assert [entry["reason"] for entry in section["degraded"]] == ["ledger_source_gap"]
        assert "bundlebees" in section["degraded"][0]["detail"]

    def test_exit_3_and_a_source_gap_are_reported_as_two_entries(
        self, tmp_path: Path
    ) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(
            ledger,
            now=FIXED_NOW,
            ingest={"source": "bundlebees", "exit_code": 3, "error_code": "source_gap"},
        )
        assert [entry["reason"] for entry in section["degraded"]] == [
            "ledger_ingest_exit_3",
            "ledger_source_gap",
        ]
        assert all(
            "bundlebees" in entry["detail"] for entry in section["degraded"]
        )

    def test_a_successful_ingest_adds_no_degraded_entry(self, tmp_path: Path) -> None:
        ledger = healthy_ledger(tmp_path)
        section = build_section(
            ledger, now=FIXED_NOW, ingest={"source": "bundlebees", "exit_code": 0}
        )
        assert section["degraded"] == []
        assert section["status"] == "live"


# ------------------------------------------------------------------ AC-004


MEASUREMENTS = ("db_bytes", "canonical_rows", "origin_rows", "cursor", "head_seq", "lag_seconds")


def assert_unavailable_with_null_measurements(section: dict, reason: str) -> None:
    assert section["status"] == "unavailable"
    assert section["error"] == reason
    assert [entry["reason"] for entry in section["degraded"]] == [reason]
    assert isinstance(section["degraded"][0]["detail"], str)
    assert section["degraded"][0]["detail"]
    for name in MEASUREMENTS:
        assert section[name] is None, name
    assert section["sources"] == []


class TestNeverASilentZero:
    def test_a_missing_ledger_is_degraded_and_every_measurement_is_null(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / "nope.sqlite3"
        section = build_section(missing, now=FIXED_NOW)
        assert_unavailable_with_null_measurements(section, "ledger_missing")

    def test_a_non_sqlite_file_is_degraded_and_every_measurement_is_null(
        self, tmp_path: Path
    ) -> None:
        bad = tmp_path / "not-a-ledger.sqlite3"
        bad.write_text("this is not sqlite\n", encoding="utf-8")
        section = build_section(bad, now=FIXED_NOW)
        assert_unavailable_with_null_measurements(section, "ledger_unreadable")

    def test_a_sqlite_file_without_ledger_tables_is_unreadable(self, tmp_path: Path) -> None:
        stranger = tmp_path / "stranger.sqlite3"
        connection = sqlite3.connect(str(stranger))
        try:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.commit()
        finally:
            connection.close()
        section = build_section(stranger, now=FIXED_NOW)
        assert_unavailable_with_null_measurements(section, "ledger_unreadable")

    def test_a_directory_path_is_unreadable(self, tmp_path: Path) -> None:
        directory = tmp_path / "ledger-dir"
        directory.mkdir()
        section = build_section(directory, now=FIXED_NOW)
        assert_unavailable_with_null_measurements(section, "ledger_unreadable")

    def test_the_degraded_detail_never_echoes_the_ledger_path(self, tmp_path: Path) -> None:
        missing = tmp_path / "private-name.sqlite3"
        section = build_section(missing, now=FIXED_NOW)
        detail = section["degraded"][0]["detail"]
        assert str(missing) not in detail
        assert "private-name.sqlite3" not in detail


# ------------------------------------------------------------------ AC-005


class TestSnapshotWiring:
    def test_the_snapshot_carries_the_rails_ledger_section_when_a_path_is_given(
        self, tmp_path: Path
    ) -> None:
        ledger = healthy_ledger(tmp_path)
        snapshot = snapshot_collector(rails_ledger=ledger).build_snapshot()
        assert "rails_ledger" in snapshot
        section = snapshot["rails_ledger"]
        assert section["canonical_rows"] == 5
        assert section["origin_rows"] == 6
        assert section["db_bytes"] == ledger.stat().st_size
        validated(snapshot)

    def test_the_snapshot_section_uses_the_collectors_clock(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "clock.sqlite3",
            events=1,
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", 1, iso(90))],
            cursors=[("bundlebees", 2, "live")],
        )
        snapshot = snapshot_collector(rails_ledger=ledger).build_snapshot()
        assert snapshot["rails_ledger"]["lag_seconds"] == 90
        assert snapshot["rails_ledger"]["collected_at"] == "2026-11-29T10:00:00Z"

    def test_a_degraded_ledger_is_named_in_the_snapshot_degraded_list(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / "nope.sqlite3"
        snapshot = snapshot_collector(rails_ledger=missing).build_snapshot()
        assert snapshot["rails_ledger"]["status"] == "unavailable"
        assert "rails_ledger" in snapshot["degraded"]
        validated(snapshot)

    def test_the_collector_passes_the_ingest_observation_to_the_section(
        self, tmp_path: Path
    ) -> None:
        ledger = healthy_ledger(tmp_path)
        snapshot = snapshot_collector(
            rails_ledger=ledger,
            ledger_ingest={"source": "bundlebees", "exit_code": 3},
        ).build_snapshot()
        reasons = [entry["reason"] for entry in snapshot["rails_ledger"]["degraded"]]
        assert reasons == ["ledger_ingest_exit_3"]
        assert "bundlebees" in snapshot["rails_ledger"]["degraded"][0]["detail"]

    def test_the_snapshot_without_a_ledger_path_has_no_rails_ledger_section(self) -> None:
        snapshot = snapshot_collector().build_snapshot()
        assert "rails_ledger" not in snapshot
        validated(snapshot)

    def test_existing_snapshots_keep_their_exact_section_set(self) -> None:
        snapshot = snapshot_collector().build_snapshot()
        envelope = {"schema", "generated_at", "collector", "degraded"}
        assert set(snapshot) - envelope == set(collector.SECTION_NAMES)


def minimal_snapshot_fields() -> dict:
    """A real snapshot without the ledger section, to validate a section in context."""
    snapshot = snapshot_collector().build_snapshot()
    snapshot.pop("rails_ledger", None)
    return snapshot


# ------------------------------------------------------------------ AC-007
# Host review 6197225381, finding 2: a malformed receipt and a receiptless source
# must never hide lag.


def reasons(section) -> list[str]:
    return [entry["reason"] for entry in section["degraded"]]


class TestLagIsNeverHidden:
    def test_a_malformed_receipt_timestamp_is_degraded_not_live(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "badtime.sqlite3",
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", 1, "not-a-timestamp")],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "degraded"
        assert "ledger_receipt_invalid" in reasons(section)
        (source,) = section["sources"]
        assert source["lag_seconds"] is None
        # Only a parseable timestamp is carried; the stored text never reaches the snapshot.
        assert source["last_import_at"] is None
        assert (source["last_import_seq"], source["cursor"], source["state"]) == (1, 2, "live")
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    @pytest.mark.parametrize(
        "imported_at",
        ["x" * 65, "bad\ntime", "late\u0085", "/srv/ledger.sqlite3", "ledger-host", "2026-11-29/09:59:30Z", "2026-11-29 09:59:30Z"],
    )
    def test_a_receipt_timestamp_the_schema_cannot_carry_is_null_and_still_flagged(
        self, tmp_path: Path, imported_at: str
    ) -> None:
        ledger = write_ledger(
            tmp_path / "oddtime.sqlite3",
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", 1, imported_at)],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "degraded"
        assert "ledger_receipt_invalid" in reasons(section)
        (source,) = section["sources"]
        assert source["last_import_at"] is None
        assert source["lag_seconds"] is None
        assert (source["last_import_seq"], source["cursor"], source["state"], source["head_seq"]) == (1, 2, "live", 1)
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    def test_a_receiptless_source_does_not_mask_another_sources_lag(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "masked.sqlite3",
            origins=[("bundlebees", 1), ("hyvv", 1)],
            receipts=[("bundlebees", 1, iso(ONE_HOUR + 1))],
            cursors=[("bundlebees", 2, "live"), ("hyvv", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        lag_entries = [entry for entry in section["degraded"] if entry["reason"] == "ledger_lag"]
        assert len(lag_entries) == 1
        assert "bundlebees" in lag_entries[0]["detail"]
        assert section["status"] == "degraded"
        # The summary still describes the least recent source, which is hyvv.
        assert section["lag_seconds"] is None

    def test_a_known_lag_of_exactly_an_hour_beside_a_receiptless_source_is_not_degraded(
        self, tmp_path: Path
    ) -> None:
        section = mixed_section(tmp_path)
        assert "ledger_lag" not in reasons(section)


# ------------------------------------------------------------------ AC-008
# Finding 3: a source that only has imported origin rows is still a source.


class TestOriginOnlySources:
    def test_a_source_present_only_in_origin_rows_is_listed(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "origins.sqlite3",
            origins=[("bundlebees", 1), ("orbit", 1), ("orbit", 2)],
            receipts=[("bundlebees", 1, iso(60))],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        sources = {row["source"]: row for row in section["sources"]}
        assert set(sources) == {"bundlebees", "orbit"}
        assert sources["orbit"] == {
            "source": "orbit", "state": None, "cursor": None, "head_seq": 2,
            "lag_seconds": None, "last_import_at": None, "last_import_seq": None,
        }

    def test_an_origin_only_source_is_a_least_recent_candidate(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "origins2.sqlite3",
            origins=[("bundlebees", 1), ("orbit", 1), ("orbit", 2)],
            receipts=[("bundlebees", 1, iso(60))],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert (section["cursor"], section["head_seq"], section["lag_seconds"]) == (None, 2, None)


# ------------------------------------------------------------------ AC-009
# Finding 4: input the snapshot cannot represent is a schema-valid failure,
# never a silently truncated list or an echoed string.


class TestUnrepresentableInput:
    def test_more_sources_than_the_schema_allows_is_an_explicit_failure(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "many.sqlite3", cursors=[(f"src{index:03d}", 1, "live") for index in range(201)]
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "unavailable"
        assert section["error"] == "ledger_unrepresentable"
        assert section["sources"] == []
        assert all(section[name] is None for name in ("db_bytes", "canonical_rows", "origin_rows",
                                                      "cursor", "head_seq", "lag_seconds"))
        assert reasons(section) == ["ledger_unrepresentable"]
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    def test_exactly_two_hundred_sources_are_represented(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "limit.sqlite3", cursors=[(f"src{index:03d}", 1, "live") for index in range(200)]
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "live"
        assert len(section["sources"]) == 200

    @pytest.mark.parametrize("name", ["x" * 101, "bad\nname", "has space", ""])
    def test_a_source_name_the_schema_cannot_carry_is_an_explicit_failure(
        self, tmp_path: Path, name: str
    ) -> None:
        ledger = write_ledger(tmp_path / "name.sqlite3", cursors=[(name, 1, "live"), ("bundlebees", 1, "live")])
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "unavailable"
        assert section["error"] == "ledger_unrepresentable"
        if name:
            assert name not in json.dumps(section)
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    @pytest.mark.parametrize(
        "next_seq, state",
        [(-1, "live"), ("abc", "live"), (2, "s" * 65), (2, "bad\nstate"), (2, "/srv/ledger.sqlite3"), (2, "has space"), (2, "")],
    )
    def test_a_cursor_the_schema_cannot_carry_is_an_explicit_failure(
        self, tmp_path: Path, next_seq, state: str
    ) -> None:
        ledger = write_ledger(tmp_path / "cursor.sqlite3", cursors=[("bundlebees", next_seq, state)])
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "unavailable"
        assert section["error"] == "ledger_unrepresentable"
        assert section["sources"] == []
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    def test_a_cursor_state_token_and_a_parseable_timestamp_are_carried(self, tmp_path: Path) -> None:
        ledger = write_ledger(
            tmp_path / "tokens.sqlite3",
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", 1, iso(30))],
            cursors=[("bundlebees", 2, "catching_up-2.v1")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        (source,) = section["sources"]
        assert source["state"] == "catching_up-2.v1"
        assert source["last_import_at"] == iso(30)
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    @pytest.mark.parametrize("suffix", ["Z", "+00:00", ""])
    def test_a_parseable_timestamp_is_carried_exactly_as_stored(self, tmp_path: Path, suffix: str) -> None:
        stored = (FIXED_NOW - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S") + suffix
        ledger = write_ledger(
            tmp_path / "formats.sqlite3",
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", 1, stored)],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        (source,) = section["sources"]
        assert source["last_import_at"] == stored
        assert source["lag_seconds"] == 30
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    def test_source_names_and_states_are_shown_as_stored_tokens(self, tmp_path: Path) -> None:
        ledger = write_ledger(tmp_path / "shown.sqlite3", cursors=[("ledger-host.example", 2, "ledger-host.example")])
        section = build_section(ledger, now=FIXED_NOW)
        (source,) = section["sources"]
        assert (source["source"], source["state"]) == ("ledger-host.example", "ledger-host.example")
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    @pytest.mark.parametrize("through_seq", [-1, "abc"])
    def test_a_receipt_seq_the_schema_cannot_carry_is_an_explicit_failure(self, tmp_path: Path, through_seq) -> None:
        ledger = write_ledger(
            tmp_path / "seq.sqlite3",
            origins=[("bundlebees", 1)],
            receipts=[("bundlebees", through_seq, iso(30))],
            cursors=[("bundlebees", 2, "live")],
        )
        section = build_section(ledger, now=FIXED_NOW)
        assert section["status"] == "unavailable"
        assert section["error"] == "ledger_unrepresentable"
        validated({"rails_ledger": section} | minimal_snapshot_fields())

    @pytest.mark.parametrize("source", ["y" * 500, "line\nbreak", "<script>"])
    def test_an_ingest_source_name_is_never_echoed_unchecked(self, tmp_path: Path, source: str) -> None:
        section = build_section(
            healthy_ledger(tmp_path), now=FIXED_NOW,
            ingest={"source": source, "exit_code": 3, "error_code": "source_gap"},
        )
        assert reasons(section)[-2:] == ["ledger_ingest_exit_3", "ledger_source_gap"]
        for entry in section["degraded"]:
            assert source not in entry["detail"]
            assert 1 <= len(entry["detail"]) <= 200
        validated({"rails_ledger": section} | minimal_snapshot_fields())

