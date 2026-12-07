"""Contracts for dynamic padding and mask-isolated tram dispatch batch packing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TramSequenceItem:
    """Variable-length sequence of per-event feature vectors for one tram."""

    tram_id: str
    steps: tuple[tuple[float, ...], ...]
    feature_names: tuple[str, ...] = ()

    @classmethod
    def from_vectors(
        cls,
        tram_id: str,
        vectors: list[list[float]] | list[tuple[float, ...]] | tuple[tuple[float, ...], ...],
        feature_names: tuple[str, ...] = (),
    ) -> "TramSequenceItem":
        """Build a validated TramSequenceItem from nested numeric sequences."""
        cleaned_steps: list[tuple[float, ...]] = []
        expected_dim: int | None = None
        for row in vectors:
            trow = tuple(float(x) for x in row)
            if expected_dim is None:
                expected_dim = len(trow)
            elif len(trow) != expected_dim:
                raise ValueError(
                    f"inconsistent feature dimension for tram {tram_id!r}: {len(trow)} != {expected_dim}"
                )
            cleaned_steps.append(trow)
        return cls(
            tram_id=str(tram_id),
            steps=tuple(cleaned_steps),
            feature_names=feature_names,
        )


@dataclass(frozen=True)
class PackedDispatchBatch:
    """Padded tensor batch (B, T_max, D) paired with strict binary mask (B, T_max)."""

    tram_ids: tuple[str, ...]
    tensor: tuple[tuple[tuple[float, ...], ...], ...]
    mask: tuple[tuple[int, ...], ...]
    lengths: tuple[int, ...]
    max_len: int
    feature_dim: int
    pad_sentinel: float
    batch_signature: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize packed batch metadata and tensors."""
        return {
            "tram_ids": list(self.tram_ids),
            "batch_size": len(self.tram_ids),
            "max_len": self.max_len,
            "feature_dim": self.feature_dim,
            "lengths": list(self.lengths),
            "pad_sentinel": self.pad_sentinel,
            "batch_signature": self.batch_signature,
            "mask": [list(row) for row in self.mask],
            "tensor": [[list(vec) for vec in seq] for seq in self.tensor],
        }


@dataclass(frozen=True)
class PackedTramProjection:
    """Pooled feature summary and scalar dispatch logit for one tram."""

    tram_id: str
    valid_steps: int
    pooled_vector: tuple[float, ...]
    max_vector: tuple[float, ...]
    dispatch_logit: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize projection output."""
        return {
            "tram_id": self.tram_id,
            "valid_steps": self.valid_steps,
            "pooled_vector": list(self.pooled_vector),
            "max_vector": list(self.max_vector),
            "dispatch_logit": self.dispatch_logit,
        }


@dataclass(frozen=True)
class BatchParityReport:
    """Comparison between individual batch=1 inference and dynamic padded batch=N."""

    max_abs_diff: float
    tolerance: float
    within_tolerance: bool
    per_tram_diffs: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        """Serialize parity report."""
        return {
            "max_abs_diff": self.max_abs_diff,
            "tolerance": self.tolerance,
            "within_tolerance": self.within_tolerance,
            "per_tram_diffs": dict(self.per_tram_diffs),
        }
