"""Unit tests for signal_outage_mux module."""

from __future__ import annotations

import math
import unittest

from tram_depot_feats.signal_outage_mux import (
    MuxPolicyConfig,
    OutageTier,
    SignalOutageMultiplexer,
)


class TestSignalOutageMux(unittest.TestCase):
    """Tests 3-tier signal outage fallback, config_hash cache purge, and OOD rejection."""

    def _make_mux(self) -> SignalOutageMultiplexer:
        baselines = {
            "T-01": {"headway_sec": 318.0, "dwell_sec": 47.0, "turnout_temp_c": 22.5, "axle_voltage_v": 24.0, "track_circuit_ma": 320.0},
            "T-02": {"headway_sec": 335.0, "dwell_sec": 49.0, "turnout_temp_c": 23.0, "axle_voltage_v": 24.2, "track_circuit_ma": 315.0},
        }
        topology = {"T-01": ["T-02"], "T-02": ["T-01"], "T-04": ["T-05"]}
        return SignalOutageMultiplexer(
            policy=MuxPolicyConfig(live_ttl_sec=90.0, neighbor_ttl_sec=600.0, ood_energy_threshold=16.0),
            depot_baselines=baselines,
            neighbor_topology=topology,
            active_config_hash="cfg-v1",
        )

    def test_tier1_live_stream_populates_neighbor_cache(self) -> None:
        mux = self._make_mux()
        res = mux.resolve_signal(
            {
                "track_id": "T-01",
                "observed_ts": "2026-12-06T07:29:30Z",
                "stream_alive": True,
                "headway_sec": 312.0,
                "dwell_sec": 45.0,
                "turnout_temp_c": 22.0,
                "axle_voltage_v": 24.0,
                "track_circuit_ma": 315.0,
            },
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.LIVE_STREAM)
        self.assertFalse(res.fallback_used)
        self.assertEqual(mux.neighbor_cache_size, 1)

    def test_tier2_neighbor_fallback_on_outage(self) -> None:
        mux = self._make_mux()
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.NEIGHBOR_CACHE)
        self.assertEqual(res.source_track_id, "T-01")
        self.assertTrue(res.fallback_used)
        self.assertEqual(res.resolved_features["headway_sec"], 314.0)

    def test_tier3_depot_baseline_fallback_when_no_neighbor(self) -> None:
        mux = self._make_mux()
        res = mux.resolve_signal(
            {"track_id": "T-04", "observed_ts": "2026-12-06T06:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        self.assertEqual(res.source_track_id, "BASELINE:T-04")
        self.assertTrue(res.fallback_used)

    def test_ood_sensor_spike_is_explicitly_rejected(self) -> None:
        mux = self._make_mux()
        res = mux.resolve_signal(
            {
                "track_id": "T-01",
                "observed_ts": "2026-12-06T07:29:50Z",
                "stream_alive": True,
                "headway_sec": 9500.0,
                "dwell_sec": 45.0,
                "turnout_temp_c": 180.0,
                "axle_voltage_v": 110.0,
                "track_circuit_ma": 1500.0,
            },
            decision_ts="2026-12-06T07:30:00Z",
            reject_ood_strictly=True,
        )
        self.assertEqual(res.tier, OutageTier.OOD_REJECTED)
        self.assertTrue(res.ood_rejected)
        self.assertGreater(res.ood_score, 16.0)
        self.assertTrue(res.ood_reasons)

    def test_nan_sensor_triggers_ood_rejection(self) -> None:
        mux = self._make_mux()
        res = mux.resolve_signal(
            {
                "track_id": "T-01",
                "observed_ts": "2026-12-06T07:29:50Z",
                "stream_alive": True,
                "headway_sec": math.nan,
                "dwell_sec": 45.0,
                "turnout_temp_c": 22.0,
                "axle_voltage_v": 24.0,
                "track_circuit_ma": 310.0,
            },
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.OOD_REJECTED)
        self.assertTrue(res.ood_rejected)

    def test_config_hash_invalidation_clears_neighbor_cache(self) -> None:
        mux = self._make_mux()
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:28:00Z",
            {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        cleared = mux.invalidate_cache("cfg-v2")
        self.assertEqual(cleared, 1)
        self.assertEqual(mux.neighbor_cache_size, 0)
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        self.assertEqual(res.config_hash, "cfg-v2")
