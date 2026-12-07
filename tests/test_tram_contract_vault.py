"""Unit tests for tram_contract_vault module."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from tram_depot_feats.depot_feat_audit import DepotFeatureAuditLedger
from tram_depot_feats.signal_outage_mux import SignalOutageMultiplexer
from tram_depot_feats.tram_contract_vault import (
    ContractNotFoundError,
    CyclicContractDagError,
    StaleContractVersionError,
    TramContractVault,
    validate_dag_acyclic,
)
from tram_depot_feats.turnout_schema_bridge import TurnoutSchemaBridge


class TestTramContractVault(unittest.TestCase):
    """Tests SQLite WAL optimistic locking, DAG cycle detection, and cache invalidation."""

    def _make_vault(self, tmpdir: str):
        bridge = TurnoutSchemaBridge()
        mux = SignalOutageMultiplexer()
        audit = DepotFeatureAuditLedger()
        vault = TramContractVault(
            db_path=Path(tmpdir) / "vault.sqlite3",
            schema_bridge=bridge,
            outage_mux=mux,
            audit_ledger=audit,
        )
        vault.bootstrap_if_empty(
            schema_family="v3",
            payload={"speed_bins": [0, 15, 25, 40]},
            dag_edges={"depot_stream_guard": [], "turnout_schema_bridge": ["depot_stream_guard"]},
        )
        return vault, bridge, mux, audit

    def test_wal_optimistic_lock_rejects_stale_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault, _, _, _ = self._make_vault(tmpdir)
            res = vault.upgrade_contract(
                expected_version=1,
                schema_family="v3",
                payload={"speed_bins": [0, 20, 40]},
                dag_edges={"depot_stream_guard": [], "turnout_schema_bridge": ["depot_stream_guard"]},
            )
            self.assertEqual(res.active_version, 2)
            with self.assertRaises(StaleContractVersionError):
                vault.upgrade_contract(
                    expected_version=1,
                    schema_family="v3",
                    payload={"speed_bins": [0, 10, 30]},
                    dag_edges={"depot_stream_guard": []},
                )

    def test_dag_cycle_detection_rejects_cyclic_lineage(self) -> None:
        order = validate_dag_acyclic({"a": [], "b": ["a"], "c": ["b"]})
        self.assertEqual(order, ["a", "b", "c"])

        with tempfile.TemporaryDirectory() as tmpdir:
            vault, _, _, _ = self._make_vault(tmpdir)
            with self.assertRaises(CyclicContractDagError):
                vault.upgrade_contract(
                    expected_version=1,
                    schema_family="v3",
                    payload={"x": 1},
                    dag_edges={
                        "depot_stream_guard": ["depot_feat_audit"],
                        "turnout_schema_bridge": ["depot_stream_guard"],
                        "depot_feat_audit": ["turnout_schema_bridge"],
                    },
                )
            self.assertEqual(vault.get_active_contract().version, 1)

    def test_upgrade_broadcasts_config_hash_invalidation_to_three_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault, bridge, mux, audit = self._make_vault(tmpdir)
            bridge.bridge_to_canonical(
                {"schema_version": "v3", "track_id": "T-01", "turnout_position": "NORMAL", "occupancy_code": 0, "aspect_signal": "PROCEED", "route_locked": True}
            )
            mux.seed_neighbor_cache(
                "T-01",
                "2026-12-06T07:25:00Z",
                {"headway_sec": 310.0, "dwell_sec": 45.0, "turnout_temp_c": 22.0, "axle_voltage_v": 24.0, "track_circuit_ma": 315.0},
            )
            audit.get_summary()
            self.assertEqual(bridge.cache_size, 1)
            self.assertEqual(mux.neighbor_cache_size, 1)
            self.assertTrue(audit.summary_cached)

            mut = vault.upgrade_contract(
                expected_version=1,
                schema_family="v3",
                payload={"speed_bins": [0, 25, 50]},
                dag_edges={"depot_stream_guard": []},
            )
            self.assertEqual(
                set(mut.invalidated_targets),
                {"turnout_schema_bridge", "signal_outage_mux", "depot_feat_audit"},
            )
            self.assertEqual(bridge.cache_size, 0)
            self.assertEqual(mux.neighbor_cache_size, 0)
            self.assertFalse(audit.summary_cached)
            self.assertEqual(bridge.active_config_hash, mut.new_config_hash)
            self.assertEqual(mux.active_config_hash, mut.new_config_hash)
            self.assertEqual(audit.active_config_hash, mut.new_config_hash)

    def test_rollback_restores_version_and_mints_fresh_config_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault, bridge, _, _ = self._make_vault(tmpdir)
            v1_hash = vault.get_active_contract().config_hash
            vault.upgrade_contract(
                expected_version=1,
                schema_family="v3",
                payload={"rev": 2},
                dag_edges={"depot_stream_guard": []},
            )
            rb = vault.rollback_contract(target_version=1, expected_version=2)
            self.assertEqual(rb.active_version, 1)
            self.assertNotEqual(rb.new_config_hash, v1_hash)
            self.assertEqual(bridge.active_config_hash, rb.new_config_hash)

    def test_rollback_to_missing_version_raises_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            vault, _, _, _ = self._make_vault(tmpdir)
            with self.assertRaises(ContractNotFoundError):
                vault.rollback_contract(target_version=99, expected_version=1)

    def test_self_loop_dag_edge_is_rejected(self) -> None:
        with self.assertRaises(CyclicContractDagError):
            validate_dag_acyclic({"turnout_schema_bridge": ["turnout_schema_bridge"]})
