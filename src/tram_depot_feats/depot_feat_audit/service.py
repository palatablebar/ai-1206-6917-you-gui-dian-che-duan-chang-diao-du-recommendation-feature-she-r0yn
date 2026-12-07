"""Hash-chained feature lineage ledger, config_hash cache invalidation, and atomic JSON export."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping
import uuid

from tram_depot_feats.depot_feat_audit.contracts import (
    AuditExportReceipt,
    AuditFrameEntry,
    AuditVerificationResult,
)


_GENESIS_HASH = "0" * 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _compute_entry_hash(
    seq: int,
    frame_id: str,
    event_type: str,
    tram_id: str,
    decision_ts: str,
    contract_version: int,
    config_hash: str,
    fallback_tier: str,
    ood_rejected: bool,
    dropped_future_count: int,
    payload_summary: Mapping[str, Any],
    prev_hash: str,
    recorded_at: str,
) -> str:
    canonical = json.dumps(
        {
            "seq": seq,
            "frame_id": frame_id,
            "event_type": event_type,
            "tram_id": tram_id,
            "decision_ts": decision_ts,
            "contract_version": contract_version,
            "config_hash": config_hash,
            "fallback_tier": fallback_tier,
            "ood_rejected": ood_rejected,
            "dropped_future_count": dropped_future_count,
            "payload_summary": payload_summary,
            "prev_hash": prev_hash,
            "recorded_at": recorded_at,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DepotFeatureAuditLedger:
    """Maintains hash-chained dispatch feature lineage and supports atomic snapshot export."""

    def __init__(self, active_config_hash: str = "bootstrap-v3") -> None:
        self._active_config_hash = active_config_hash
        self._entries: list[AuditFrameEntry] = []
        self._summary_cache: dict[str, Any] | None = None
        self._invalidation_count = 0

    @property
    def active_config_hash(self) -> str:
        """Return currently bound config_hash."""
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        """Return number of summary cache invalidations triggered."""
        return self._invalidation_count

    @property
    def summary_cached(self) -> bool:
        """Return True when aggregate summary view cache is populated."""
        return self._summary_cache is not None

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Clear cached summary view and rebind config_hash upon contract mutation."""
        cleared = 1 if self._summary_cache is not None else 0
        self._summary_cache = None
        if new_config_hash:
            self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def record_frame(
        self,
        tram_id: str,
        decision_ts: str,
        contract_version: int,
        config_hash: str,
        fallback_tier: str,
        ood_rejected: bool,
        dropped_future_count: int,
        payload_summary: Mapping[str, Any] | None = None,
        event_type: str = "FEATURE_FRAME",
        frame_id: str | None = None,
    ) -> AuditFrameEntry:
        """Append one hash-chained feature lineage record and invalidate stale summary cache."""
        seq = len(self._entries) + 1
        prev_hash = self._entries[-1].entry_hash if self._entries else _GENESIS_HASH
        fid = frame_id or f"FRM-{seq:06d}-{uuid.uuid4().hex[:8]}"
        summary = dict(payload_summary or {})
        recorded_at = _utc_now_iso()
        entry_hash = _compute_entry_hash(
            seq=seq,
            frame_id=fid,
            event_type=event_type,
            tram_id=tram_id,
            decision_ts=decision_ts,
            contract_version=contract_version,
            config_hash=config_hash,
            fallback_tier=fallback_tier,
            ood_rejected=bool(ood_rejected),
            dropped_future_count=int(dropped_future_count),
            payload_summary=summary,
            prev_hash=prev_hash,
            recorded_at=recorded_at,
        )
        entry = AuditFrameEntry(
            seq=seq,
            frame_id=fid,
            event_type=event_type,
            tram_id=tram_id,
            decision_ts=decision_ts,
            contract_version=contract_version,
            config_hash=config_hash,
            fallback_tier=fallback_tier,
            ood_rejected=bool(ood_rejected),
            dropped_future_count=int(dropped_future_count),
            payload_summary=summary,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            recorded_at=recorded_at,
        )
        self._entries.append(entry)
        self._summary_cache = None
        return entry

    def load_entries(self, entries: list[AuditFrameEntry]) -> None:
        """Replace in-memory entries from persistent storage."""
        self._entries = list(entries)
        self._summary_cache = None

    def list_entries(self, limit: int | None = None) -> list[AuditFrameEntry]:
        """Return recorded audit entries ordered by sequence number."""
        if limit is None or limit <= 0:
            return list(self._entries)
        return list(self._entries[-limit:])

    def get_summary(self) -> dict[str, Any]:
        """Compute or return cached tier breakdown and lineage summary."""
        if self._summary_cache is not None:
            return dict(self._summary_cache)
        tier_counts: dict[str, int] = {}
        ood_count = 0
        future_dropped_total = 0
        for entry in self._entries:
            tier_counts[entry.fallback_tier] = tier_counts.get(entry.fallback_tier, 0) + 1
            if entry.ood_rejected:
                ood_count += 1
            future_dropped_total += entry.dropped_future_count
        summary = {
            "total_entries": len(self._entries),
            "active_config_hash": self._active_config_hash,
            "tier_counts": tier_counts,
            "ood_rejected_count": ood_count,
            "future_dropped_total": future_dropped_total,
        }
        self._summary_cache = summary
        return dict(summary)

    def verify_hash_chain(self) -> AuditVerificationResult:
        """Recompute hashes from genesis and verify unbroken ledger integrity."""
        expected_prev = _GENESIS_HASH
        for idx, entry in enumerate(self._entries, start=1):
            if entry.seq != idx:
                return AuditVerificationResult(
                    valid=False,
                    total_entries=len(self._entries),
                    broken_seq=entry.seq,
                    reason=f"sequence_gap_expected_{idx}_got_{entry.seq}",
                )
            if entry.prev_hash != expected_prev:
                return AuditVerificationResult(
                    valid=False,
                    total_entries=len(self._entries),
                    broken_seq=entry.seq,
                    reason="prev_hash_mismatch",
                )
            recomputed = _compute_entry_hash(
                seq=entry.seq,
                frame_id=entry.frame_id,
                event_type=entry.event_type,
                tram_id=entry.tram_id,
                decision_ts=entry.decision_ts,
                contract_version=entry.contract_version,
                config_hash=entry.config_hash,
                fallback_tier=entry.fallback_tier,
                ood_rejected=entry.ood_rejected,
                dropped_future_count=entry.dropped_future_count,
                payload_summary=entry.payload_summary,
                prev_hash=entry.prev_hash,
                recorded_at=entry.recorded_at,
            )
            if entry.entry_hash != recomputed:
                return AuditVerificationResult(
                    valid=False,
                    total_entries=len(self._entries),
                    broken_seq=entry.seq,
                    reason="entry_hash_tampered",
                )
            expected_prev = entry.entry_hash
        return AuditVerificationResult(
            valid=True,
            total_entries=len(self._entries),
            broken_seq=None,
            reason="ok",
        )

    def export_snapshot_atomic(self, output_path: str | Path) -> AuditExportReceipt:
        """Write JSON audit snapshot to same-directory temp file and replace atomically."""
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        verification = self.verify_hash_chain()
        payload = {
            "exported_at": _utc_now_iso(),
            "active_config_hash": self._active_config_hash,
            "summary": self.get_summary(),
            "verification": verification.to_dict(),
            "entries": [entry.to_dict() for entry in self._entries],
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=False)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

        tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        return AuditExportReceipt(
            export_path=str(target),
            entry_count=len(self._entries),
            active_config_hash=self._active_config_hash,
            sha256_digest=digest,
            chain_valid=verification.valid,
        )
