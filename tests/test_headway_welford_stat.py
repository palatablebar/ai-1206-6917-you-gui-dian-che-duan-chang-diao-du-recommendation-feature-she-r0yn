"""Unit tests for headway_welford_stat module."""

from __future__ import annotations

import math
import unittest

from tram_depot_feats.headway_welford_stat import (
    RunningWelfordAccumulator,
    WelfordConfig,
    fit_historical_window,
    merge_welford_states,
    standardize_features,
)


class TestHeadwayWelfordStat(unittest.TestCase):
    """Tests Welford numerical stability, zero-variance protection, and window isolation."""

    def test_large_offset_and_zero_variance_stability(self) -> None:
        acc = RunningWelfordAccumulator(name="headway_sec", eps=1e-8)
        offset = 1e8
        samples = [offset + 1.0, offset + 2.0, offset + 3.0, offset + 4.0]
        for x in samples:
            acc.update(x)
        state = acc.finalize()
        self.assertAlmostEqual(state.mean, offset + 2.5, places=6)
        self.assertAlmostEqual(state.variance, 1.25, places=6)
        self.assertFalse(state.zero_variance_flag)

        const_model = fit_historical_window(
            records=[
                {"event_ts": "2026-12-06T04:00:00Z", "headway_sec": 300.0, "dwell_sec": 45.0},
                {"event_ts": "2026-12-06T04:05:00Z", "headway_sec": 300.0, "dwell_sec": 55.0},
            ],
            fit_cutoff_ts="2026-12-06T05:00:00Z",
            config=WelfordConfig(feature_names=("headway_sec", "dwell_sec")),
        )
        res = standardize_features(const_model, {"headway_sec": 310.0, "dwell_sec": 50.0})
        self.assertEqual(res.normalized_values["headway_sec"], 0.0)
        self.assertEqual(res.normalized_values["dwell_sec"], 0.0)
        self.assertIn("headway_sec", res.zero_var_channels)

    def test_fit_strictly_excludes_records_after_cutoff(self) -> None:
        records = [
            {"event_ts": "2026-12-06T05:00:00Z", "headway_sec": 300.0},
            {"event_ts": "2026-12-06T05:30:00Z", "headway_sec": 320.0},
            {"event_ts": "2026-12-06T06:00:01Z", "headway_sec": 9000.0},
        ]
        model = fit_historical_window(
            records=records,
            fit_cutoff_ts="2026-12-06T06:00:00Z",
            config=WelfordConfig(feature_names=("headway_sec",)),
        )
        self.assertEqual(model.kept_historical_records, 2)
        self.assertEqual(model.skipped_future_records, 1)
        self.assertAlmostEqual(model.channels["headway_sec"].mean, 310.0, places=6)

    def test_parallel_merge_matches_single_pass(self) -> None:
        vals_a = [100.0, 120.0, 140.0]
        vals_b = [160.0, 180.0, 200.0, 220.0]
        acc_a = RunningWelfordAccumulator("dwell_sec")
        acc_b = RunningWelfordAccumulator("dwell_sec")
        acc_all = RunningWelfordAccumulator("dwell_sec")
        for v in vals_a:
            acc_a.update(v)
            acc_all.update(v)
        for v in vals_b:
            acc_b.update(v)
            acc_all.update(v)
        merged = merge_welford_states(acc_a.finalize(), acc_b.finalize())
        expected = acc_all.finalize()
        self.assertEqual(merged.count, expected.count)
        self.assertAlmostEqual(merged.mean, expected.mean, places=9)
        self.assertAlmostEqual(merged.variance, expected.variance, places=9)

    def test_missing_and_sentinel_values_do_not_pollute_fit(self) -> None:
        records = [
            {"event_ts": "2026-12-06T04:00:00Z", "headway_sec": 300.0},
            {"event_ts": "2026-12-06T04:05:00Z", "headway_sec": -999.0},
            {"event_ts": "2026-12-06T04:10:00Z", "headway_sec": "N/A"},
            {"event_ts": "2026-12-06T04:15:00Z", "headway_sec": 340.0},
        ]
        model = fit_historical_window(
            records, "2026-12-06T05:00:00Z", config=WelfordConfig(feature_names=("headway_sec",))
        )
        self.assertEqual(model.channels["headway_sec"].count, 2)
        self.assertAlmostEqual(model.channels["headway_sec"].mean, 320.0, places=6)

    def test_z_score_clipping_and_missing_channel_fallback(self) -> None:
        records = [
            {"event_ts": "2026-12-06T04:00:00Z", "headway_sec": 300.0, "dwell_sec": 40.0},
            {"event_ts": "2026-12-06T04:10:00Z", "headway_sec": 310.0, "dwell_sec": 50.0},
        ]
        model = fit_historical_window(
            records,
            "2026-12-06T05:00:00Z",
            config=WelfordConfig(feature_names=("headway_sec", "dwell_sec")),
        )
        res = standardize_features(model, {"headway_sec": 10000.0, "dwell_sec": None}, clip_z=5.0)
        self.assertEqual(res.normalized_values["headway_sec"], 5.0)
        self.assertEqual(res.normalized_values["dwell_sec"], 0.0)
        self.assertIn("headway_sec", res.clipped_channels)
        self.assertIn("dwell_sec", res.missing_channels)

    def test_single_sample_channel_marks_zero_variance_safely(self) -> None:
        model = fit_historical_window(
            [{"event_ts": "2026-12-06T04:00:00Z", "headway_sec": 315.0}],
            "2026-12-06T05:00:00Z",
            config=WelfordConfig(feature_names=("headway_sec",)),
        )
        self.assertTrue(model.channels["headway_sec"].zero_variance_flag)
        res = standardize_features(model, {"headway_sec": 350.0})
        self.assertEqual(res.normalized_values["headway_sec"], 0.0)
        self.assertTrue(math.isfinite(res.normalized_values["headway_sec"]))
