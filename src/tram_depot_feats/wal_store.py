"""SQLite WAL persistence layer for audit frames, telemetry cache, and Welford snapshots."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Mapping

from tram_depot_feats.depot_feat_audit.contracts import AuditFrameEntry


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TramWalStore:
    """Thread-safe SQLite WAL store supporting BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a WAL-configured SQLite connection with busy timeout."""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside an atomic SQLite BEGIN IMMEDIATE transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_frames (
                    seq INTEGER PRIMARY KEY,
                    frame_id TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    tram_id TEXT NOT NULL,
                    decision_ts TEXT NOT NULL,
                    contract_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    fallback_tier TEXT NOT NULL,
                    ood_rejected INTEGER NOT NULL,
                    dropped_future_count INTEGER NOT NULL,
                    payload_summary_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS welford_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    fit_cutoff_iso TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    model_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS depot_telemetry_cache (
                    cache_key TEXT PRIMARY KEY,
                    track_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    observed_ts TEXT NOT NULL,
                    features_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
        finally:
            conn.close()

    def append_audit_entry(self, entry: AuditFrameEntry) -> None:
        """Persist one hash-chained audit entry under BEGIN IMMEDIATE."""
        with self.begin_immediate() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO audit_frames (
                    seq, frame_id, event_type, tram_id, decision_ts,
                    contract_version, config_hash, fallback_tier,
                    ood_rejected, dropped_future_count, payload_summary_json,
                    prev_hash, entry_hash, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.seq,
                    entry.frame_id,
                    entry.event_type,
                    entry.tram_id,
                    entry.decision_ts,
                    entry.contract_version,
                    entry.config_hash,
                    entry.fallback_tier,
                    int(entry.ood_rejected),
                    entry.dropped_future_count,
                    json.dumps(entry.payload_summary, sort_keys=True, ensure_ascii=False),
                    entry.prev_hash,
                    entry.entry_hash,
                    entry.recorded_at,
                ),
            )

    def load_audit_entries(self) -> list[AuditFrameEntry]:
        """Load persisted audit entries in ascending sequence order."""
        conn = self.connect()
        try:
            rows = conn.execute("SELECT * FROM audit_frames ORDER BY seq ASC").fetchall()
            result: list[AuditFrameEntry] = []
            for row in rows:
                result.append(
                    AuditFrameEntry(
                        seq=int(row["seq"]),
                        frame_id=str(row["frame_id"]),
                        event_type=str(row["event_type"]),
                        tram_id=str(row["tram_id"]),
                        decision_ts=str(row["decision_ts"]),
                        contract_version=int(row["contract_version"]),
                        config_hash=str(row["config_hash"]),
                        fallback_tier=str(row["fallback_tier"]),
                        ood_rejected=bool(row["ood_rejected"]),
                        dropped_future_count=int(row["dropped_future_count"]),
                        payload_summary=json.loads(row["payload_summary_json"]),
                        prev_hash=str(row["prev_hash"]),
                        entry_hash=str(row["entry_hash"]),
                        recorded_at=str(row["recorded_at"]),
                    )
                )
            return result
        finally:
            conn.close()

    def save_welford_snapshot(
        self,
        snapshot_id: str,
        fit_cutoff_iso: str,
        config_hash: str,
        model_dict: Mapping[str, Any],
    ) -> None:
        """Persist fitted Welford statistics snapshot."""
        with self.begin_immediate() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO welford_snapshots (
                    snapshot_id, fit_cutoff_iso, config_hash, model_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    fit_cutoff_iso,
                    config_hash,
                    json.dumps(model_dict, sort_keys=True, ensure_ascii=False),
                    _utc_now_iso(),
                ),
            )
