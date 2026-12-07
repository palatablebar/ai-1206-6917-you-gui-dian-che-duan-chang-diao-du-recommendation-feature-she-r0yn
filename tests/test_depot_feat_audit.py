"""Unit tests for depot_feat_audit module."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import tempfile
import unittest

from tram_depot_feats.depot_feat_audit import DepotFeatureAuditLedger


class TestDepotFeatAudit(unittest.TestCase):
    """Tests hash-chain ledger verification, cache invalidation, and atomic os.replace export."""

    def test_records_entries_and_verifies_unbroken_hash_chain(self) -> None:
        ledger = DepotFeatureAuditLedger(active_config_hash="hash-1")
        ledger.record_frame(
            tram_id="0001",
            decision_ts="2026-12-06T07:30:00Z",
            contract_version=1,
            config_hash="hash-1",
            fallback_tier="L1_LIVE",
            ood_rejected=False,
            dropped_future_count=0,
            payload_summary={"dispatch_logit": 0.42},
        )
        ledger.record_frame(
            tram_id="0002",
            decision_ts="2026-12-06T07:31:00Z",
            contract_version=1,
            config_hash="hash-1",
            fallback_tier="L2_NEIGHBOR",
            ood_rejected=False,
            dropped_future_count=1,
            payload_summary={"dispatch_logit": 0.15},
        )
        ver = ledger.verify_hash_chain()
        self.assertTrue(ver.valid)
        self.assertEqual(ver.total_entries, 2)
        self.assertIsNone(ver.broken_seq)

    def test_detects_tampered_entry_hash(self) -> None:
        ledger = DepotFeatureAuditLedger(active_config_hash="hash-1")
        e1 = ledger.record_frame("0001", "2026-12-06T07:30:00Z", 1, "hash-1", "L1_LIVE", False, 0)
        e2 = ledger.record_frame("0002", "2026-12-06T07:31:00Z", 1, "hash-1", "L3_BASELINE", False, 0)
        tampered = dataclasses.replace(e2, fallback_tier="L1_LIVE")
        ledger.load_entries([e1, tampered])
        ver = ledger.verify_hash_chain()
        self.assertFalse(ver.valid)
        self.assertEqual(ver.broken_seq, 2)
        self.assertEqual(ver.reason, "entry_hash_tampered")

    def test_detects_prev_hash_mismatch(self) -> None:
        ledger = DepotFeatureAuditLedger(active_config_hash="hash-1")
        e1 = ledger.record_frame("0001", "2026-12-06T07:30:00Z", 1, "hash-1", "L1_LIVE", False, 0)
        e2 = ledger.record_frame("0002", "2026-12-06T07:31:00Z", 1, "hash-1", "L1_LIVE", False, 0)
        broken = dataclasses.replace(e2, prev_hash="f" * 64)
        ledger.load_entries([e1, broken])
        ver = ledger.verify_hash_chain()
        self.assertFalse(ver.valid)
        self.assertEqual(ver.reason, "prev_hash_mismatch")

    def test_atomic_json_export_leaves_no_temp_files(self) -> None:
        ledger = DepotFeatureAuditLedger(active_config_hash="hash-1")
        ledger.record_frame("0042", "2026-12-06T07:30:00Z", 1, "hash-1", "L1_LIVE", False, 2)
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "nested" / "audit_snapshot.json"
            receipt = ledger.export_snapshot_atomic(target)
            self.assertTrue(target.is_file())
            self.assertTrue(receipt.chain_valid)
            self.assertEqual(receipt.entry_count, 1)
            leftover_temps = list(target.parent.glob("*.tmp.*"))
            self.assertEqual(leftover_temps, [])
            parsed = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(parsed["entries"][0]["tram_id"], "0042")

    def test_summary_cache_invalidation_clears_and_rebinds_hash(self) -> None:
        ledger = DepotFeatureAuditLedger(active_config_hash="hash-a")
        ledger.record_frame("0001", "2026-12-06T07:30:00Z", 1, "hash-a", "OOD_REJECTED", True, 0)
        summary = ledger.get_summary()
        self.assertEqual(summary["ood_rejected_count"], 1)
        self.assertTrue(ledger.summary_cached)

        cleared = ledger.invalidate_cache("hash-b")
        self.assertEqual(cleared, 1)
        self.assertFalse(ledger.summary_cached)
        self.assertEqual(ledger.active_config_hash, "hash-b")

    def test_list_entries_respects_limit(self) -> None:
        ledger = DepotFeatureAuditLedger()
        for idx in range(5):
            ledger.record_frame(f"000{idx}", "2026-12-06T07:30:00Z", 1, "hash-a", "L1_LIVE", False, 0)
        tail = ledger.list_entries(limit=2)
        self.assertEqual([e.tram_id for e in tail], ["0003", "0004"])
