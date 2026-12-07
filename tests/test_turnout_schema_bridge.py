"""Unit tests for turnout_schema_bridge module."""

from __future__ import annotations

import unittest

from tram_depot_feats.turnout_schema_bridge import (
    SchemaCacheMismatchError,
    SchemaPolicyConfig,
    TurnoutSchemaBridge,
    UnsupportedSchemaVersionError,
    compute_speed_bin,
    map_turnout_position,
)


class TestTurnoutSchemaBridge(unittest.TestCase):
    """Tests v1->v2->v3 translation, binning alignment, and config_hash cache invalidation."""

    def test_bridges_v1_payload_to_canonical_v3(self) -> None:
        bridge = TurnoutSchemaBridge(active_config_hash="hash-a")
        res = bridge.bridge_to_canonical(
            {
                "schema_version": "v1",
                "track_id": "T-01",
                "turnout_position": 1,
                "occupancy_code": 0,
                "aspect_signal": "R",
                "route_locked": True,
                "speed_limit_kph": 20.0,
            }
        )
        self.assertEqual(res.source_version, "v1")
        self.assertEqual(res.target_version, "v3")
        self.assertEqual(res.position_code, 1.0)
        self.assertEqual(res.aspect_severity, 1.0)
        self.assertEqual(res.speed_bin, 2)
        self.assertIn("bridged_v1_to_v2", res.compatibility_warnings)
        self.assertIn("bridged_v2_to_v3", res.compatibility_warnings)

    def test_bridges_v2_speed_band_and_shunt_mode(self) -> None:
        bridge = TurnoutSchemaBridge(active_config_hash="hash-a")
        res = bridge.bridge_to_canonical(
            {
                "schema_version": "v2",
                "track_id": "T-02",
                "turnout_position": "MID",
                "occupancy_code": 0,
                "aspect_signal": "SHUNT",
                "route_locked": True,
                "speed_band": "LOW_25",
            }
        )
        self.assertEqual(res.position_code, 0.5)
        self.assertEqual(res.speed_kph_aligned, 25.0)
        self.assertEqual(res.shunt_flag, 1.0)
        self.assertEqual(res.axle_balance_bin, 1.0)

    def test_cache_hit_and_config_hash_invalidation(self) -> None:
        bridge = TurnoutSchemaBridge(active_config_hash="hash-1")
        payload = {
            "schema_version": "v3",
            "track_id": "T-03",
            "turnout_position": "NORMAL",
            "occupancy_code": 0,
            "aspect_signal": "PROCEED",
            "route_locked": True,
            "speed_limit_kph": 40.0,
            "axle_counter_delta": 0,
        }
        first = bridge.bridge_to_canonical(payload)
        second = bridge.bridge_to_canonical(payload)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(bridge.cache_size, 1)

        cleared = bridge.invalidate_cache("hash-2")
        self.assertEqual(cleared, 1)
        self.assertEqual(bridge.cache_size, 0)
        self.assertEqual(bridge.active_config_hash, "hash-2")

        third = bridge.bridge_to_canonical(payload)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-2")

    def test_rejects_mismatched_payload_config_hash(self) -> None:
        bridge = TurnoutSchemaBridge(active_config_hash="hash-live")
        with self.assertRaises(SchemaCacheMismatchError):
            bridge.bridge_to_canonical(
                {
                    "schema_version": "v3",
                    "track_id": "T-01",
                    "turnout_position": "NORMAL",
                    "occupancy_code": 0,
                    "aspect_signal": "PROCEED",
                    "route_locked": True,
                    "config_hash": "hash-stale",
                }
            )

    def test_rejects_unsupported_schema_version(self) -> None:
        bridge = TurnoutSchemaBridge(active_config_hash="hash-live")
        with self.assertRaises(UnsupportedSchemaVersionError):
            bridge.bridge_to_canonical({"schema_version": "v99", "track_id": "T-01"})

    def test_speed_binning_and_turnout_position_helpers(self) -> None:
        edges = (0.0, 15.0, 25.0, 40.0, 60.0)
        self.assertEqual(compute_speed_bin(12.0, edges), 1)
        self.assertEqual(compute_speed_bin(25.0, edges), 2)
        self.assertEqual(compute_speed_bin(75.0, edges), 5)
        pos, unknown = map_turnout_position("UNKNOWN_POS")
        self.assertEqual(pos, 0.5)
        self.assertTrue(unknown)

    def test_policy_update_recomputes_bins_without_stale_cache(self) -> None:
        bridge = TurnoutSchemaBridge(active_config_hash="hash-old")
        payload = {
            "schema_version": "v3",
            "track_id": "T-04",
            "turnout_position": "NORMAL",
            "occupancy_code": 0,
            "aspect_signal": "PROCEED",
            "route_locked": True,
            "speed_limit_kph": 30.0,
        }
        before = bridge.bridge_to_canonical(payload)
        self.assertEqual(before.speed_bin, 3)

        new_policy = SchemaPolicyConfig(speed_bin_edges_kph=(0.0, 35.0, 70.0), track_buckets=8)
        bridge.update_policy(new_policy, new_config_hash="hash-new")
        after = bridge.bridge_to_canonical(payload)
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.speed_bin, 1)
        self.assertEqual(after.config_hash, "hash-new")
