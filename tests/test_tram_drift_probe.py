"""Unit tests for tram_drift_probe module."""

from __future__ import annotations

import math
import unittest

from tram_depot_feats.tram_drift_probe import (
    DriftProbeConfig,
    compute_precision_recall_summary,
    compute_psi,
    evaluate_depot_drift,
)


class TestTramDriftProbe(unittest.TestCase):
    """Tests PSI calculation, empty-bucket safety, outage rate, and zero-positive handling."""

    def test_zero_positive_and_empty_labels_return_safe_finite_metrics(self) -> None:
        zero_pos = compute_precision_recall_summary([0, 0, 0, 0], [0.1, 0.2, 0.4, 0.3])
        self.assertEqual(zero_pos.positive_count, 0)
        self.assertEqual(zero_pos.pr_auc_proxy, 0.0)
        self.assertEqual(zero_pos.status, "ZERO_POSITIVES_SAFE")
        self.assertTrue(math.isfinite(zero_pos.brier_score))

        empty_res = compute_precision_recall_summary([], [])
        self.assertEqual(empty_res.status, "EMPTY_LABELS")
        self.assertEqual(empty_res.total_samples, 0)

    def test_psi_handles_empty_buckets_without_nan_or_division_error(self) -> None:
        expected = [300.0, 305.0, 310.0, 315.0, 320.0, 325.0]
        actual = [500.0, 510.0, 520.0, 530.0]
        rep = compute_psi("headway_sec", expected, actual, config=DriftProbeConfig(num_bins=6))
        self.assertTrue(math.isfinite(rep.psi))
        self.assertGreater(rep.empty_bin_count, 0)
        self.assertEqual(rep.status, "ALERT")

    def test_psi_handles_empty_series_gracefully(self) -> None:
        rep = compute_psi("dwell_sec", [], [40.0, 45.0])
        self.assertEqual(rep.psi, 0.0)
        self.assertEqual(rep.status, "INSUFFICIENT_DATA")

    def test_constant_expected_distribution_collapses_duplicate_edges(self) -> None:
        expected = [300.0] * 10
        actual = [300.0] * 8
        rep = compute_psi("headway_sec", expected, actual)
        self.assertAlmostEqual(rep.psi, 0.0, places=6)
        self.assertEqual(rep.status, "OK")

    def test_evaluate_depot_drift_tracks_outage_and_ood_rates(self) -> None:
        exp_frames = [{"headway_sec": 300.0 + i * 5.0, "dwell_sec": 45.0} for i in range(10)]
        act_frames = [
            {"headway_sec": 302.0, "dwell_sec": 45.0, "tier": "L1_LIVE"},
            {"headway_sec": 310.0, "dwell_sec": 46.0, "tier": "L2_NEIGHBOR", "fallback_used": True},
            {"headway_sec": 320.0, "dwell_sec": 47.0, "tier": "L3_BASELINE", "fallback_used": True},
            {"headway_sec": 325.0, "dwell_sec": 48.0, "tier": "OOD_REJECTED", "ood_rejected": True},
        ]
        report = evaluate_depot_drift(
            expected_frames=exp_frames,
            actual_frames=act_frames,
            feature_names=("headway_sec", "dwell_sec"),
            y_true=[0, 1, 0, 1],
            y_score=[0.2, 0.8, 0.3, 0.9],
            config=DriftProbeConfig(num_bins=4, outage_alert_rate=0.5),
        )
        self.assertEqual(report.outage_count, 3)
        self.assertAlmostEqual(report.outage_rate, 0.75, places=6)
        self.assertAlmostEqual(report.ood_rate, 0.25, places=6)
        self.assertTrue(any(a.startswith("outage_rate_high:") for a in report.alerts))

    def test_balanced_labels_produce_valid_pr_auc_proxy(self) -> None:
        summary = compute_precision_recall_summary([1, 0, 1, 0], [0.95, 0.2, 0.85, 0.1])
        self.assertEqual(summary.status, "OK")
        self.assertAlmostEqual(summary.pr_auc_proxy, 1.0, places=6)
        self.assertLess(summary.brier_score, 0.05)
