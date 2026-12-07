"""Unit tests for signal_outage_mux module."""

from __future__ import annotations

import math
import unittest

from tram_depot_feats.signal_outage_mux import (
    MuxPolicyConfig,
    OutageTier,
    SignalOutageMultiplexer,
)


class _InMemoryCacheStore:
    """Deterministic test double mirroring TramWalStore neighbor cache protocol."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def save_neighbor_cache_entry(self, cache_key, track_id, config_hash, observed_ts, features):
        self.rows[cache_key] = {
            "cache_key": cache_key,
            "track_id": track_id,
            "config_hash": config_hash,
            "observed_ts": observed_ts,
            "features": dict(features),
        }

    def load_neighbor_cache_entries(self, config_hash):
        return [dict(row) for row in self.rows.values() if row["config_hash"] == config_hash]

    def purge_neighbor_cache(self, retain_config_hash):
        stale = [k for k, row in self.rows.items() if row["config_hash"] != retain_config_hash]
        for key in stale:
            del self.rows[key]
        return len(stale)


_FULL_FEATS = ["headway_sec", "dwell_sec", "turnout_temp_c", "axle_voltage_v", "track_circuit_ma"]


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
        # Neighbor reading is mapped onto T-02 baseline: 335 + (314 - 318) = 331
        self.assertEqual(res.resolved_features["headway_sec"], 331.0)
        self.assertEqual(res.calibration["method"], "baseline_offset_shrink")
        self.assertEqual(res.calibration["selected_track_id"], "T-01")
        self.assertTrue(res.neighbor_candidates)
        self.assertTrue(res.neighbor_candidates[0]["eligible"])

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

    def test_calibration_maps_neighbor_reading_onto_target_baseline(self) -> None:
        mux = self._make_mux()
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 300.0, "dwell_sec": 40.0, "turnout_temp_c": 20.0, "axle_voltage_v": 23.0, "track_circuit_ma": 300.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.NEIGHBOR_CACHE)
        # headway: T-02 baseline 335 + (300 - T-01 baseline 318) = 317
        self.assertAlmostEqual(res.resolved_features["headway_sec"], 317.0)
        # dwell: 49 + (40 - 47) = 42
        self.assertAlmostEqual(res.resolved_features["dwell_sec"], 42.0)
        self.assertEqual(res.calibration["raw_source_track_id"], "T-01")
        self.assertEqual(res.calibration["per_channel_baseline_offset"]["headway_sec"], 17.0)
        self.assertEqual(res.source_track_id, "T-01")

    def test_neighbor_self_baseline_gate_rejects_divergent_reading(self) -> None:
        policy = MuxPolicyConfig(neighbor_baseline_gate_z=2.5, neighbor_offset_gate_z=4.0)
        mux = SignalOutageMultiplexer(
            policy=policy,
            depot_baselines={
                "T-01": {"headway_sec": 318.0, "headway_std": 28.0},
                "T-02": {"headway_sec": 335.0, "headway_std": 30.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
        )
        # headway 900 vs T-01 mean 318 / std 28 -> z ~ 20.8, far beyond the gate
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 900.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        self.assertEqual(res.outage_reason, "neighbor_gate_rejected")
        candidate = res.neighbor_candidates[0]
        self.assertFalse(candidate["eligible"])
        self.assertTrue(any("neighbor_self_baseline_gate" in r for r in candidate["rejection_reasons"]))

    def test_inter_track_offset_gate_rejects_baseline_gap(self) -> None:
        # T-01 and T-02 headway baselines differ by 300 against a target std of 10 -> z=30
        policy = MuxPolicyConfig(neighbor_baseline_gate_z=100.0, neighbor_offset_gate_z=4.0)
        mux = SignalOutageMultiplexer(
            policy=policy,
            depot_baselines={
                "T-01": {"headway_sec": 300.0, "headway_std": 10.0},
                "T-02": {"headway_sec": 600.0, "headway_std": 10.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
        )
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 302.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        candidate = res.neighbor_candidates[0]
        self.assertTrue(any("inter_track_offset_gate" in r for r in candidate["rejection_reasons"]))

    def test_disabling_neighbor_borrow_skips_straight_to_baseline(self) -> None:
        policy = MuxPolicyConfig(enable_neighbor_borrow=False)
        mux = SignalOutageMultiplexer(
            policy=policy,
            depot_baselines={
                "T-01": {"headway_sec": 318.0},
                "T-02": {"headway_sec": 335.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
        )
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        self.assertEqual(res.outage_reason, "neighbor_borrow_disabled")
        self.assertEqual(res.neighbor_candidates, ())

    def test_out_of_order_late_sample_cannot_overwrite_newer_cache(self) -> None:
        mux = self._make_mux()
        feats_new = {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0}
        feats_old = {k: v + 50.0 for k, v in feats_new.items()}
        self.assertTrue(mux.seed_neighbor_cache("T-01", "2026-12-06T07:28:00Z", feats_new))
        # Same track, older timestamp arriving late must be refused
        self.assertFalse(mux.seed_neighbor_cache("T-01", "2026-12-06T07:20:00Z", feats_old))
        self.assertEqual(mux.stale_write_rejected_count, 1)
        self.assertEqual(mux.neighbor_cache_size, 1)
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.NEIGHBOR_CACHE)
        # Newer sample's raw headway 314 -> calibrated 331, not the late 364 -> 381
        self.assertEqual(res.resolved_features["headway_sec"], 331.0)

    def test_equal_timestamp_rewrite_is_also_refused_for_determinism(self) -> None:
        mux = self._make_mux()
        feats_a = {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0}
        feats_b = {k: v + 10.0 for k, v in feats_a.items()}
        mux.seed_neighbor_cache("T-01", "2026-12-06T07:28:00Z", feats_a)
        self.assertFalse(mux.seed_neighbor_cache("T-01", "2026-12-06T07:28:00Z", feats_b))
        self.assertEqual(mux.stale_write_rejected_count, 1)

    def test_live_frame_flags_stale_late_report_but_keeps_live_features(self) -> None:
        mux = self._make_mux()
        first = {
            "track_id": "T-01",
            "observed_ts": "2026-12-06T07:29:30Z",
            "stream_alive": True,
            "headway_sec": 312.0,
            "dwell_sec": 45.0,
            "turnout_temp_c": 22.0,
            "axle_voltage_v": 24.0,
            "track_circuit_ma": 315.0,
        }
        res1 = mux.resolve_signal(first, decision_ts="2026-12-06T07:30:00Z")
        self.assertEqual(res1.tier, OutageTier.LIVE_STREAM)
        late = dict(first, observed_ts="2026-12-06T07:29:20Z", headway_sec=330.0)
        res2 = mux.resolve_signal(late, decision_ts="2026-12-06T07:30:00Z")
        self.assertEqual(res2.tier, OutageTier.LIVE_STREAM)
        self.assertTrue(res2.stale_sample_dropped)
        self.assertEqual(mux.stale_write_rejected_count, 1)
        # The late reading still resolves as live, but the cached sample stays the newer one
        self.assertEqual(res2.resolved_features["headway_sec"], 330.0)

    def test_neighbor_cache_survives_restart_under_same_contract(self) -> None:
        store = _InMemoryCacheStore()
        mux1 = SignalOutageMultiplexer(
            policy=MuxPolicyConfig(),
            depot_baselines={
                "T-01": {"headway_sec": 318.0},
                "T-02": {"headway_sec": 335.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
            cache_store=store,
        )
        mux1.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        self.assertEqual(len(store.rows), 1)

        mux2 = SignalOutageMultiplexer(
            policy=MuxPolicyConfig(),
            depot_baselines={
                "T-01": {"headway_sec": 318.0},
                "T-02": {"headway_sec": 335.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
            cache_store=store,
        )
        self.assertEqual(mux2.neighbor_cache_size, 1)
        res = mux2.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.NEIGHBOR_CACHE)
        self.assertEqual(res.source_track_id, "T-01")
        self.assertEqual(res.config_hash, "cfg-v1")

    def test_expired_neighbor_sample_ignored_after_restart(self) -> None:
        store = _InMemoryCacheStore()
        mux1 = SignalOutageMultiplexer(
            policy=MuxPolicyConfig(neighbor_ttl_sec=600.0),
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
            cache_store=store,
        )
        mux1.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:10:00Z",
            {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        mux2 = SignalOutageMultiplexer(
            policy=MuxPolicyConfig(neighbor_ttl_sec=600.0),
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
            cache_store=store,
        )
        # Sample restores into memory (1200s old at decision time) but fails the TTL gate
        self.assertEqual(mux2.neighbor_cache_size, 1)
        res = mux2.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        self.assertTrue(any("neighbor_ttl_expired" in r for r in res.neighbor_candidates[0]["rejection_reasons"]))

    def test_old_contract_cache_never_enters_frames_after_contract_switch(self) -> None:
        store = _InMemoryCacheStore()
        mux1 = SignalOutageMultiplexer(
            policy=MuxPolicyConfig(),
            depot_baselines={
                "T-01": {"headway_sec": 318.0},
                "T-02": {"headway_sec": 335.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
            cache_store=store,
        )
        mux1.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 314.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        # Contract switch purges the old hash from both memory and persistence
        cleared = mux1.invalidate_cache("cfg-v2")
        self.assertEqual(cleared, 1)
        self.assertEqual(mux1.neighbor_cache_size, 0)
        self.assertEqual(store.load_neighbor_cache_entries("cfg-v1"), [])

        # A fresh process under the new contract cannot see the legacy samples
        mux2 = SignalOutageMultiplexer(
            policy=MuxPolicyConfig(),
            depot_baselines={
                "T-01": {"headway_sec": 318.0},
                "T-02": {"headway_sec": 335.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v2",
            cache_store=store,
        )
        self.assertEqual(mux2.neighbor_cache_size, 0)
        res = mux2.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.DEPOT_BASELINE)
        self.assertEqual(res.config_hash, "cfg-v2")

    def test_shrinkage_dampens_calibrated_residual(self) -> None:
        policy = MuxPolicyConfig(calibration_shrink=0.5)
        mux = SignalOutageMultiplexer(
            policy=policy,
            depot_baselines={
                "T-01": {"headway_sec": 318.0},
                "T-02": {"headway_sec": 335.0},
            },
            neighbor_topology={"T-02": ["T-01"]},
            active_config_hash="cfg-v1",
        )
        mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:27:00Z",
            {"headway_sec": 300.0, "dwell_sec": 46.0, "turnout_temp_c": 22.1, "axle_voltage_v": 24.0, "track_circuit_ma": 319.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-02", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        # 335 + 0.5 * (300 - 318) = 326
        self.assertAlmostEqual(res.resolved_features["headway_sec"], 326.0)
        self.assertEqual(res.calibration["shrink"], 0.5)

    def test_freshest_eligible_neighbor_is_selected(self) -> None:
        mux = self._make_mux()
        # Topology for T-01: T-02 only; seed T-02 twice and verify newest wins
        mux.seed_neighbor_cache(
            "T-02",
            "2026-12-06T07:22:00Z",
            {"headway_sec": 300.0, "dwell_sec": 44.0, "turnout_temp_c": 21.0, "axle_voltage_v": 23.5, "track_circuit_ma": 300.0},
        )
        mux.seed_neighbor_cache(
            "T-02",
            "2026-12-06T07:28:00Z",
            {"headway_sec": 320.0, "dwell_sec": 48.0, "turnout_temp_c": 23.0, "axle_voltage_v": 24.3, "track_circuit_ma": 318.0},
        )
        res = mux.resolve_signal(
            {"track_id": "T-01", "observed_ts": "2026-12-06T07:00:00Z", "stream_alive": False},
            decision_ts="2026-12-06T07:30:00Z",
        )
        self.assertEqual(res.tier, OutageTier.NEIGHBOR_CACHE)
        self.assertEqual(res.calibration["selected_track_id"], "T-02")
        # Newest raw headway 320 -> T-01 baseline 318 + (320 - 335) = 303
        self.assertAlmostEqual(res.resolved_features["headway_sec"], 303.0)

