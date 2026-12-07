"""Unit tests for depot_stream_guard module."""

from __future__ import annotations

import math
import unittest

from tram_depot_feats.depot_stream_guard import (
    StreamGuardConfig,
    TramIdentifierError,
    coerce_optional_float,
    guard_turnaround_stream,
    is_null_sentinel,
    normalize_tram_id,
    parse_utc_epoch,
)


class TestDepotStreamGuard(unittest.TestCase):
    """Tests temporal leakage protection, tram ID normalization, and sentinel guards."""

    def test_strict_causal_cutoff_and_future_label_stripping(self) -> None:
        events = [
            {
                "event_ts": "2026-12-06T07:20:00Z",
                "headway_sec": 300.0,
                "dwell_sec": 40.0,
                "turnaround_sec": 240.0,
                "future_on_time_rate": 0.99,
                "realized_punctuality_label": 1,
            },
            {
                "event_ts": "2026-12-06T07:30:00Z",
                "headway_sec": 320.0,
                "dwell_sec": 44.0,
                "turnaround_sec": 250.0,
                "post_dispatch_on_time": 1,
            },
            {
                "event_ts": "2026-12-06T07:30:01Z",
                "headway_sec": 999.0,
                "dwell_sec": 90.0,
                "turnaround_sec": 400.0,
                "next_departure_delay_sec": 45.0,
            },
        ]
        snap = guard_turnaround_stream(
            tram_id="0042",
            decision_ts="2026-12-06T07:30:00Z",
            events=events,
        )
        self.assertEqual(snap.turnaround_count, 2)
        self.assertEqual(snap.dropped_future_count, 1)
        self.assertEqual(snap.latest_headway_sec, 320.0)
        self.assertIn("future_on_time_rate", snap.stripped_label_fields)
        self.assertIn("realized_punctuality_label", snap.stripped_label_fields)
        for evt in snap.kept_events:
            self.assertNotIn("future_on_time_rate", evt.metadata)
            self.assertNotIn("realized_punctuality_label", evt.metadata)
            self.assertNotIn("post_dispatch_on_time", evt.metadata)

    def test_tram_id_preserves_leading_zeros_and_cleans_fullwidth(self) -> None:
        self.assertEqual(normalize_tram_id("0042"), "0042")
        self.assertEqual(normalize_tram_id("０００７\u200b "), "0007")
        self.assertEqual(normalize_tram_id("Ｔ－００１９\ufeff"), "T-0019")

    def test_tram_id_rejects_empty_and_sentinel_tokens(self) -> None:
        for bad in (None, "", "   ", "\u200b", "N/A", "null", "--", True):
            with self.assertRaises(TramIdentifierError):
                normalize_tram_id(bad)

    def test_null_sentinel_detection_and_numeric_bounds(self) -> None:
        self.assertTrue(is_null_sentinel(-999))
        self.assertTrue(is_null_sentinel("N/A"))
        self.assertTrue(is_null_sentinel(math.nan))
        self.assertFalse(is_null_sentinel(0.0))
        val, dirty = coerce_optional_float(-9999, min_bound=10.0, max_bound=1000.0)
        self.assertIsNone(val)
        self.assertTrue(dirty)
        ok_val, ok_dirty = coerce_optional_float("315.5", min_bound=10.0, max_bound=1000.0)
        self.assertEqual(ok_val, 315.5)
        self.assertFalse(ok_dirty)

    def test_timezone_normalization_enforces_utc_boundary(self) -> None:
        # 15:30:00+08:00 == 07:30:00Z (included), 15:30:01+08:00 == 07:30:01Z (dropped)
        events = [
            {"event_ts": "2026-12-06T15:30:00+08:00", "headway_sec": 305.0},
            {"event_ts": "2026-12-06T15:30:01+08:00", "headway_sec": 500.0},
        ]
        snap = guard_turnaround_stream("0011", "2026-12-06T07:30:00Z", events)
        self.assertEqual(snap.turnaround_count, 1)
        self.assertEqual(snap.dropped_future_count, 1)
        self.assertEqual(snap.latest_headway_sec, 305.0)

    def test_lookback_window_drops_stale_events(self) -> None:
        cfg = StreamGuardConfig(max_lookback_sec=600.0)
        events = [
            {"event_ts": "2026-12-06T07:10:00Z", "headway_sec": 280.0},
            {"event_ts": "2026-12-06T07:25:00Z", "headway_sec": 310.0},
        ]
        snap = guard_turnaround_stream("0003", "2026-12-06T07:30:00Z", events, config=cfg)
        self.assertEqual(snap.dropped_stale_count, 1)
        self.assertEqual(snap.turnaround_count, 1)
        self.assertEqual(snap.last_event_age_sec, 300.0)

    def test_sentinel_values_do_not_corrupt_mean_dwell(self) -> None:
        events = [
            {"event_ts": "2026-12-06T07:20:00Z", "headway_sec": 300.0, "dwell_sec": -999},
            {"event_ts": "2026-12-06T07:25:00Z", "headway_sec": 320.0, "dwell_sec": 45.0},
            {"event_ts": "2026-12-06T07:28:00Z", "headway_sec": 310.0, "dwell_sec": "N/A"},
        ]
        snap = guard_turnaround_stream("0009", "2026-12-06T07:30:00Z", events)
        self.assertEqual(snap.mean_dwell_sec, 45.0)
        self.assertGreaterEqual(snap.sanitized_null_count, 2)
        epoch, iso = parse_utc_epoch("2026-12-06T07:30:00Z")
        self.assertEqual(iso, "2026-12-06T07:30:00Z")
        self.assertGreater(epoch, 0.0)
