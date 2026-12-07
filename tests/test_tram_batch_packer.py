"""Unit tests for tram_batch_packer module."""

from __future__ import annotations

import math
import unittest

from tram_depot_feats.tram_batch_packer import (
    TramSequenceItem,
    masked_pool_and_project,
    pack_masked_batch,
    verify_single_vs_batch_parity,
)


class TestTramBatchPacker(unittest.TestCase):
    """Tests dynamic padding mask isolation and single-vs-batch invariance."""

    def test_single_vs_batch_parity_under_extreme_padding_sentinels(self) -> None:
        items = [
            TramSequenceItem.from_vectors("0001", [[0.1, -0.2, 0.5, 1.0]]),
            TramSequenceItem.from_vectors(
                "0002",
                [[0.3, 0.4, -0.1, 0.2], [0.5, 0.2, 0.1, 0.4], [-0.2, 0.6, 0.3, 0.8]],
            ),
            TramSequenceItem.from_vectors("0003", [[-0.4, 0.1, 0.7, -0.5], [0.2, 0.3, 0.0, 0.1]]),
        ]
        weights = (0.42, -0.31, 0.27, 0.18)
        report = verify_single_vs_batch_parity(
            items, weights=weights, bias=0.05, pad_sentinel=-99999.0, tolerance=1e-6
        )
        self.assertTrue(report.within_tolerance)
        self.assertLess(report.max_abs_diff, 1e-12)

    def test_positive_extreme_padding_never_leaks_into_max_pool(self) -> None:
        items = [
            TramSequenceItem.from_vectors("0001", [[1.0, 2.0]]),
            TramSequenceItem.from_vectors("0002", [[0.5, 0.5], [1.5, 1.5], [2.0, 2.5]]),
        ]
        batch = pack_masked_batch(items, pad_sentinel=1e9)
        projections = masked_pool_and_project(batch, weights=(1.0, 1.0))
        self.assertEqual(projections[0].max_vector, (1.0, 2.0))
        self.assertEqual(projections[0].pooled_vector, (1.0, 2.0))
        self.assertEqual(projections[0].valid_steps, 1)

    def test_mask_dimensions_and_lengths_match_input(self) -> None:
        items = [
            TramSequenceItem.from_vectors("0001", [[1.0, 2.0], [3.0, 4.0]]),
            TramSequenceItem.from_vectors("0002", [[5.0, 6.0]]),
        ]
        batch = pack_masked_batch(items, pad_sentinel=-9999.0)
        self.assertEqual(batch.max_len, 2)
        self.assertEqual(batch.feature_dim, 2)
        self.assertEqual(batch.lengths, (2, 1))
        self.assertEqual(batch.mask, ((1, 1), (1, 0)))

    def test_empty_sequence_item_produces_zero_vector_safely(self) -> None:
        items = [
            TramSequenceItem.from_vectors("0001", []),
            TramSequenceItem.from_vectors("0002", [[1.0, 2.0]]),
        ]
        batch = pack_masked_batch(items, pad_sentinel=-9999.0)
        projs = masked_pool_and_project(batch, weights=(0.5, 0.5), bias=0.25)
        self.assertEqual(projs[0].valid_steps, 0)
        self.assertEqual(projs[0].pooled_vector, (0.0, 0.0))
        self.assertEqual(projs[0].dispatch_logit, 0.25)

    def test_non_finite_input_values_are_sanitized(self) -> None:
        item = TramSequenceItem.from_vectors("0004", [[math.nan, math.inf, 1.5]])
        batch = pack_masked_batch([item])
        self.assertEqual(batch.tensor[0][0], (0.0, 0.0, 1.5))

    def test_rejects_mismatched_feature_dimensions(self) -> None:
        a = TramSequenceItem.from_vectors("0001", [[1.0, 2.0]])
        b = TramSequenceItem.from_vectors("0002", [[1.0, 2.0, 3.0]])
        with self.assertRaises(ValueError):
            pack_masked_batch([a, b])
