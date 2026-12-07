"""RED tests for LEDGER-UNREADABLE: a ledger the collector may not stat is unreadable.

Host review on workflow#215 (accepted out of scope there) found that the
rails-ledger builder probes the configured path with ``Path.exists()`` and
``Path.is_file()`` before its ``OSError`` handler. On Python 3.12 those probes
let ``PermissionError`` escape (for example when a parent directory cannot be
searched), which aborts the whole snapshot; on later versions the same probe
swallows it and the ledger is wrongly reported as missing.

The fix this RED pins: one guarded stat of the configured path. A path that
does not exist (``FileNotFoundError``, or ``NotADirectoryError`` when a parent
component is a regular file) is ``ledger_missing``; any other failure to stat
it is ``ledger_unreadable``; neither raises, and neither echoes the path.

A permission failure is simulated by making ``os.stat`` raise
``PermissionError`` for the ledger path only, so the tests behave the same as
root and on every supported Python. Tests that already pass at the RED are the
contract's regression ACs.
"""

from __future__ import annotations

import errno
import importlib.util
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RAILS_LEDGER_MODULE = ROOT / "contrib" / "rizzstack-observability" / "rails_ledger.py"
FIXED_NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
MEASUREMENTS = ("db_bytes", "canonical_rows", "origin_rows", "cursor", "head_seq", "lag_seconds")

LEDGER_SCHEMA = """
CREATE TABLE event_rows (ingest_seq INTEGER PRIMARY KEY, chain_id TEXT NOT NULL);
CREATE TABLE imported_origin_rows (chain_id TEXT NOT NULL, seq INTEGER NOT NULL);
CREATE TABLE import_receipts (
    receipt_seq INTEGER PRIMARY KEY,
    chain_id TEXT NOT NULL,
    through_seq INTEGER NOT NULL,
    imported_at TEXT NOT NULL
);
CREATE TABLE import_cursors (chain_id TEXT PRIMARY KEY, next_seq INTEGER NOT NULL, state TEXT NOT NULL);
"""


def rails_ledger_module():
    spec = importlib.util.spec_from_file_location("rizzstack_rails_ledger_unreadable", RAILS_LEDGER_MODULE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_section(path: Path) -> dict:
    return rails_ledger_module().build_rails_ledger_section(path, now=FIXED_NOW)


def small_ledger(path: Path) -> Path:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(LEDGER_SCHEMA)
        connection.execute(
            "INSERT INTO import_receipts (chain_id, through_seq, imported_at) VALUES (?, ?, ?)",
            ("bundlebees", 3, "2026-12-06T11:59:00Z"),
        )
        connection.execute("INSERT INTO import_cursors VALUES (?, ?, ?)", ("bundlebees", 4, "live"))
        connection.commit()
    finally:
        connection.close()
    return path


def fail_stat_for(monkeypatch: pytest.MonkeyPatch, target: Path, exc: OSError) -> None:
    """Make os.stat raise exc for target only; every other path stats normally."""
    real_stat = os.stat
    wanted = os.fspath(target)

    def fake_stat(path, *args, **kwargs):
        if not isinstance(path, int) and os.fspath(path) == wanted:
            raise exc
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fake_stat)


def assert_unavailable(section: dict, reason: str, *, private: str) -> None:
    assert section["status"] == "unavailable"
    assert section["error"] == reason
    assert [entry["reason"] for entry in section["degraded"]] == [reason]
    detail = section["degraded"][0]["detail"]
    assert isinstance(detail, str) and detail
    assert private not in detail
    for name in MEASUREMENTS:
        assert section[name] is None, name
    assert section["sources"] == []


# ------------------------------------------------------------------ AC-001


class TestAStatFailureIsUnreadable:
    @pytest.mark.parametrize(
        "exc",
        [
            PermissionError(errno.EACCES, "Permission denied"),
            PermissionError(errno.EPERM, "Operation not permitted"),
            OSError(errno.EIO, "Input/output error"),
        ],
        ids=["EACCES", "EPERM", "EIO"],
    )
    def test_a_ledger_that_cannot_be_statted_is_unreadable_not_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: OSError
    ) -> None:
        ledger = small_ledger(tmp_path / "private-ledger.sqlite3")
        fail_stat_for(monkeypatch, ledger, exc)
        section = build_section(ledger)
        assert_unavailable(section, "ledger_unreadable", private="private-ledger")

    def test_a_ledger_that_does_not_exist_behind_a_denied_parent_is_unreadable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Whether the file is there cannot be known: unreadable, never "missing".
        ledger = tmp_path / "sealed" / "private-ledger.sqlite3"
        fail_stat_for(monkeypatch, ledger, PermissionError(errno.EACCES, "Permission denied"))
        section = build_section(ledger)
        assert_unavailable(section, "ledger_unreadable", private="private-ledger")


# ------------------------------------------------------------------ AC-002 (regression)


class TestMissingStaysMissing:
    def test_a_path_that_does_not_exist_is_missing(self, tmp_path: Path) -> None:
        section = build_section(tmp_path / "private-ledger.sqlite3")
        assert_unavailable(section, "ledger_missing", private="private-ledger")

    def test_a_path_under_a_regular_file_is_missing(self, tmp_path: Path) -> None:
        blocker = tmp_path / "plain-file"
        blocker.write_text("not a directory\n", encoding="utf-8")
        section = build_section(blocker / "private-ledger.sqlite3")
        assert_unavailable(section, "ledger_missing", private="private-ledger")

    def test_a_simulated_file_not_found_is_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = small_ledger(tmp_path / "private-ledger.sqlite3")
        fail_stat_for(monkeypatch, ledger, FileNotFoundError(errno.ENOENT, "No such file or directory"))
        section = build_section(ledger)
        assert_unavailable(section, "ledger_missing", private="private-ledger")


# ------------------------------------------------------------------ AC-003 (regression)


class TestReadableLedgersAreUnchanged:
    def test_a_readable_ledger_is_still_read(self, tmp_path: Path) -> None:
        ledger = small_ledger(tmp_path / "ledger.sqlite3")
        section = build_section(ledger)
        assert section["status"] == "live"
        assert section["error"] is None
        assert section["db_bytes"] == ledger.stat().st_size
        assert [row["source"] for row in section["sources"]] == ["bundlebees"]

    def test_a_directory_is_still_unreadable(self, tmp_path: Path) -> None:
        directory = tmp_path / "private-ledger-dir"
        directory.mkdir()
        section = build_section(directory)
        assert_unavailable(section, "ledger_unreadable", private="private-ledger")

    def test_a_stat_failure_on_another_path_does_not_affect_the_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = small_ledger(tmp_path / "ledger.sqlite3")
        fail_stat_for(monkeypatch, tmp_path / "elsewhere", PermissionError(errno.EACCES, "Permission denied"))
        section = build_section(ledger)
        assert section["status"] == "live"
