"""Mask-isolated dynamic padding batch packer preserving single vs batch parity."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Sequence

from tram_depot_feats.tram_batch_packer.contracts import (
    BatchParityReport,
    PackedDispatchBatch,
    PackedTramProjection,
    TramSequenceItem,
)


def _compute_batch_signature(
    tram_ids: tuple[str, ...],
    lengths: tuple[int, ...],
    max_len: int,
    feature_dim: int,
) -> str:
    payload = {
        "tram_ids": list(tram_ids),
        "lengths": list(lengths),
        "max_len": max_len,
        "feature_dim": feature_dim,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def pack_masked_batch(
    items: Sequence[TramSequenceItem],
    pad_sentinel: float = -9999.0,
    feature_dim: int | None = None,
) -> PackedDispatchBatch:
    """Pad variable-length tram sequences to uniform (B, T_max, D) with strict binary masks."""
    if not items:
        return PackedDispatchBatch(
            tram_ids=(),
            tensor=(),
            mask=(),
            lengths=(),
            max_len=0,
            feature_dim=feature_dim or 0,
            pad_sentinel=float(pad_sentinel),
            batch_signature=_compute_batch_signature((), (), 0, feature_dim or 0),
        )

    inferred_dim = feature_dim
    for item in items:
        if item.steps:
            dim = len(item.steps[0])
            if inferred_dim is None:
                inferred_dim = dim
            elif dim != inferred_dim:
                raise ValueError(
                    f"batch feature dimension mismatch: {dim} != {inferred_dim} for {item.tram_id!r}"
                )
    resolved_dim = inferred_dim if inferred_dim is not None else 0
    max_len = max((len(item.steps) for item in items), default=0)

    pad_val = float(pad_sentinel)
    pad_row = tuple(pad_val for _ in range(resolved_dim))
    tensor_rows: list[tuple[tuple[float, ...], ...]] = []
    mask_rows: list[tuple[int, ...]] = []
    lengths: list[int] = []
    tram_ids: list[str] = []

    for item in items:
        valid_len = len(item.steps)
        lengths.append(valid_len)
        tram_ids.append(item.tram_id)
        sanitized_steps: list[tuple[float, ...]] = []
        for step in item.steps:
            sanitized_steps.append(
                tuple(0.0 if not math.isfinite(float(v)) else float(v) for v in step)
            )
        pad_count = max_len - valid_len
        padded_seq = tuple(sanitized_steps) + tuple(pad_row for _ in range(pad_count))
        mask_seq = tuple(1 for _ in range(valid_len)) + tuple(0 for _ in range(pad_count))
        tensor_rows.append(padded_seq)
        mask_rows.append(mask_seq)

    tram_tuple = tuple(tram_ids)
    len_tuple = tuple(lengths)
    return PackedDispatchBatch(
        tram_ids=tram_tuple,
        tensor=tuple(tensor_rows),
        mask=tuple(mask_rows),
        lengths=len_tuple,
        max_len=max_len,
        feature_dim=resolved_dim,
        pad_sentinel=pad_val,
        batch_signature=_compute_batch_signature(tram_tuple, len_tuple, max_len, resolved_dim),
    )


def masked_pool_and_project(
    batch: PackedDispatchBatch,
    weights: Sequence[float],
    bias: float = 0.0,
) -> tuple[PackedTramProjection, ...]:
    """Compute strictly masked mean/max pooling and projection; padded slots never leak."""
    dim = batch.feature_dim
    if dim > 0 and len(weights) < dim:
        raise ValueError(f"weights length {len(weights)} < feature_dim {dim}")

    results: list[PackedTramProjection] = []
    for idx, tram_id in enumerate(batch.tram_ids):
        seq = batch.tensor[idx]
        seq_mask = batch.mask[idx]

        valid_count = 0
        sums = [0.0] * dim
        max_vals: list[float] | None = None

        for step_vec, flag in zip(seq, seq_mask):
            if flag != 1:
                continue
            valid_count += 1
            if max_vals is None:
                max_vals = [float(v) for v in step_vec]
            else:
                for d_idx, val in enumerate(step_vec):
                    fval = float(val)
                    if fval > max_vals[d_idx]:
                        max_vals[d_idx] = fval
            for d_idx, val in enumerate(step_vec):
                sums[d_idx] += float(val)

        if valid_count == 0 or max_vals is None:
            pooled = tuple(0.0 for _ in range(dim))
            max_tuple = tuple(0.0 for _ in range(dim))
            logit = float(bias)
        else:
            pooled = tuple(s / valid_count for s in sums)
            max_tuple = tuple(max_vals)
            logit = float(bias) + sum(pooled[d] * float(weights[d]) for d in range(dim))

        results.append(
            PackedTramProjection(
                tram_id=tram_id,
                valid_steps=valid_count,
                pooled_vector=pooled,
                max_vector=max_tuple,
                dispatch_logit=logit,
            )
        )
    return tuple(results)


def verify_single_vs_batch_parity(
    items: Sequence[TramSequenceItem],
    weights: Sequence[float],
    bias: float = 0.0,
    pad_sentinel: float = -9999.0,
    tolerance: float = 1e-6,
) -> BatchParityReport:
    """Verify per-tram inference in batch=N matches isolated batch=1 within tolerance."""
    if not items:
        return BatchParityReport(
            max_abs_diff=0.0,
            tolerance=tolerance,
            within_tolerance=True,
            per_tram_diffs={},
        )

    packed_batch = pack_masked_batch(items, pad_sentinel=pad_sentinel)
    batch_outputs = masked_pool_and_project(packed_batch, weights=weights, bias=bias)

    per_tram_diffs: dict[str, float] = {}
    max_diff = 0.0

    for item, batch_proj in zip(items, batch_outputs):
        single_batch = pack_masked_batch([item], pad_sentinel=pad_sentinel)
        single_proj = masked_pool_and_project(single_batch, weights=weights, bias=bias)[0]
        logit_diff = abs(batch_proj.dispatch_logit - single_proj.dispatch_logit)
        vec_diff = max(
            (abs(a - b) for a, b in zip(batch_proj.pooled_vector, single_proj.pooled_vector)),
            default=0.0,
        )
        max_vec_diff = max(
            (abs(a - b) for a, b in zip(batch_proj.max_vector, single_proj.max_vector)),
            default=0.0,
        )
        item_diff = max(logit_diff, vec_diff, max_vec_diff)
        per_tram_diffs[item.tram_id] = item_diff
        if item_diff > max_diff:
            max_diff = item_diff

    return BatchParityReport(
        max_abs_diff=max_diff,
        tolerance=tolerance,
        within_tolerance=max_diff < tolerance,
        per_tram_diffs=per_tram_diffs,
    )
