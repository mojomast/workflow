"""Read-only monitor section for the rizzstack-rails audit ledger (LEDGER-WATCH).

The observability snapshot carries one optional ``rails_ledger`` section built
here. It reports the ledger's on-disk size, its canonical and imported-origin
row counts, the import cursor and stored origin head of the least recently
imported source, how long ago that source last imported successfully, one row
per source, and explicit ``degraded`` entries for the size, row and lag
thresholds and for ingest failures (exit 3, ``source_gap``).

A missing or unreadable ledger is an ``unavailable`` section whose measurements
are all null: never a silent zero. Degraded details are generic and never echo
the ledger's filesystem path. The ledger is opened with ``mode=ro`` and
``PRAGMA query_only=ON``; nothing here writes. Standard library only, so the
module deploys beside ``collector.py``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

LEDGER_MAX_DB_BYTES = 3 * 1024**3
LEDGER_MAX_CANONICAL_ROWS = 2_000_000
LEDGER_MAX_LAG_SECONDS = 3600

_LEDGER_TABLES = frozenset(
    {"event_rows", "imported_origin_rows", "import_receipts", "import_cursors"}
)
_MEASUREMENTS = ("db_bytes", "canonical_rows", "origin_rows", "cursor", "head_seq", "lag_seconds")


def _entry(reason: str, detail: str) -> dict[str, str]:
    return {"reason": reason, "detail": detail}


def threshold_degraded(
    *, db_bytes: int | None, canonical_rows: int | None, lag_seconds: int | None
) -> list[dict[str, str]]:
    """Degraded entries for every measurement strictly over its threshold.

    The order is fixed (size, rows, lag). A null measurement is unknown, and
    an unknown measurement is never over a threshold.
    """
    entries: list[dict[str, str]] = []
    if db_bytes is not None and db_bytes > LEDGER_MAX_DB_BYTES:
        entries.append(_entry("ledger_size", f"ledger is {db_bytes} bytes, over {LEDGER_MAX_DB_BYTES}"))
    if canonical_rows is not None and canonical_rows > LEDGER_MAX_CANONICAL_ROWS:
        entries.append(_entry(
            "ledger_rows", f"ledger holds {canonical_rows} canonical rows, over {LEDGER_MAX_CANONICAL_ROWS}"
        ))
    if lag_seconds is not None and lag_seconds > LEDGER_MAX_LAG_SECONDS:
        entries.append(_entry(
            "ledger_lag",
            f"last successful import was {lag_seconds} s ago, over {LEDGER_MAX_LAG_SECONDS} s",
        ))
    return entries


def ingest_degraded(ingest: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """Degraded entries for a failed ingest observation, naming its source."""
    if not ingest:
        return []
    source = str(ingest.get("source") or "unknown")
    entries: list[dict[str, str]] = []
    if ingest.get("exit_code") == 3:
        entries.append(_entry("ledger_ingest_exit_3", f"ingest of source {source} exited 3"))
    if ingest.get("error_code") == "source_gap":
        entries.append(_entry("ledger_source_gap", f"source {source} reported source_gap"))
    return entries


def _utc_string(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _unavailable(now: datetime, reason: str, detail: str) -> dict[str, Any]:
    section: dict[str, Any] = {"status": "unavailable", "error": reason, "collected_at": _utc_string(now)}
    section.update({name: None for name in _MEASUREMENTS})
    section["sources"] = []
    section["degraded"] = [_entry(reason, detail)]
    return section


def _read_ledger(db_path: Path) -> dict[str, Any]:
    """Read the counts and per-source facts; raises sqlite3.Error or ValueError."""
    connection = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not _LEDGER_TABLES <= tables:
            raise ValueError("ledger tables missing")
        canonical = connection.execute("SELECT COUNT(*) FROM event_rows").fetchone()[0]
        origins = connection.execute("SELECT COUNT(*) FROM imported_origin_rows").fetchone()[0]
        cursors = {
            chain: (next_seq, state)
            for chain, next_seq, state in connection.execute(
                "SELECT chain_id, next_seq, state FROM import_cursors"
            )
        }
        heads = dict(connection.execute(
            "SELECT chain_id, MAX(seq) FROM imported_origin_rows GROUP BY chain_id"
        ))
        receipts: dict[str, tuple[str, int]] = {}
        for chain, imported_at, through_seq in connection.execute(
            "SELECT chain_id, imported_at, through_seq FROM import_receipts ORDER BY receipt_seq"
        ):
            receipts[chain] = (imported_at, through_seq)
    finally:
        connection.close()
    return {"canonical": canonical, "origins": origins, "cursors": cursors,
            "heads": heads, "receipts": receipts}


def _source_rows(facts: Mapping[str, Any], now: datetime) -> list[dict[str, Any]]:
    names = sorted(set(facts["cursors"]) | set(facts["receipts"]))
    rows = []
    for name in names:
        next_seq, state = facts["cursors"].get(name, (None, None))
        imported_at, through_seq = facts["receipts"].get(name, (None, None))
        moment = _parse_utc(imported_at)
        lag = int((now - moment).total_seconds()) if moment is not None else None
        rows.append({
            "source": name,
            "state": state,
            "cursor": next_seq,
            "head_seq": facts["heads"].get(name),
            "lag_seconds": lag,
            "last_import_at": imported_at,
            "last_import_seq": through_seq,
        })
    return rows


def _least_recent(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The source with the oldest successful import; no receipt counts as oldest."""
    if not rows:
        return None
    unimported = [row for row in rows if row["last_import_at"] is None]
    if unimported:
        return unimported[0]
    return min(rows, key=lambda row: (-(row["lag_seconds"] or 0), row["source"]))


def build_rails_ledger_section(
    db_path: Path | str, *, now: datetime, ingest: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Build the ``rails_ledger`` snapshot section from a read-only ledger read."""
    path = Path(db_path)
    if not path.exists():
        return _unavailable(now, "ledger_missing", "the configured rails ledger does not exist")
    if not path.is_file():
        return _unavailable(now, "ledger_unreadable", "the configured rails ledger is not a file")
    try:
        db_bytes = path.stat().st_size
        facts = _read_ledger(path)
    except (sqlite3.Error, ValueError, OSError):
        return _unavailable(now, "ledger_unreadable", "the configured rails ledger could not be read as a rails ledger")

    rows = _source_rows(facts, now)
    worst = _least_recent(rows)
    lag = worst["lag_seconds"] if worst else None
    degraded = threshold_degraded(db_bytes=db_bytes, canonical_rows=facts["canonical"], lag_seconds=lag)
    degraded += ingest_degraded(ingest)
    return {
        "status": "degraded" if degraded else "live",
        "error": None,
        "collected_at": _utc_string(now),
        "db_bytes": db_bytes,
        "canonical_rows": facts["canonical"],
        "origin_rows": facts["origins"],
        "cursor": worst["cursor"] if worst else None,
        "head_seq": worst["head_seq"] if worst else None,
        "lag_seconds": lag,
        "sources": rows,
        "degraded": degraded,
    }
