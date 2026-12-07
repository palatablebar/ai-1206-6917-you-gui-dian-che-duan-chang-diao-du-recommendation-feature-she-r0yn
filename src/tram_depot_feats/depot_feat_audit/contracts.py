"""Contracts for dispatch feature lineage audit ledger and atomic snapshot export."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AuditFrameEntry:
    """Tamper-evident hash-chained record of a dispatched feature frame or policy event."""

    seq: int
    frame_id: str
    event_type: str
    tram_id: str
    decision_ts: str
    contract_version: int
    config_hash: str
    fallback_tier: str
    ood_rejected: bool
    dropped_future_count: int
    payload_summary: dict[str, Any]
    prev_hash: str
    entry_hash: str
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger entry to dictionary."""
        return {
            "seq": self.seq,
            "frame_id": self.frame_id,
            "event_type": self.event_type,
            "tram_id": self.tram_id,
            "decision_ts": self.decision_ts,
            "contract_version": self.contract_version,
            "config_hash": self.config_hash,
            "fallback_tier": self.fallback_tier,
            "ood_rejected": self.ood_rejected,
            "dropped_future_count": self.dropped_future_count,
            "payload_summary": dict(self.payload_summary),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class AuditVerificationResult:
    """Result of full hash-chain integrity check over audit entries."""

    valid: bool
    total_entries: int
    broken_seq: int | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize verification summary."""
        return {
            "valid": self.valid,
            "total_entries": self.total_entries,
            "broken_seq": self.broken_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AuditExportReceipt:
    """Receipt returned after atomic os.replace JSON export."""

    export_path: str
    entry_count: int
    active_config_hash: str
    sha256_digest: str
    chain_valid: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize export receipt."""
        return {
            "export_path": self.export_path,
            "entry_count": self.entry_count,
            "active_config_hash": self.active_config_hash,
            "sha256_digest": self.sha256_digest,
            "chain_valid": self.chain_valid,
        }
