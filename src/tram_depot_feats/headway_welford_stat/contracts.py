"""Contracts for online Welford headway and dwell standardization."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


DEFAULT_WELFORD_FEATURES: tuple[str, ...] = (
    "headway_sec",
    "dwell_sec",
    "turnaround_sec",
    "speed_limit_kph",
)


@dataclass(frozen=True)
class WelfordConfig:
    """Configuration controlling numerical epsilon, z-score clipping, and feature names."""

    eps: float = 1e-8
    clip_z: float = 8.0
    feature_names: tuple[str, ...] = DEFAULT_WELFORD_FEATURES

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "WelfordConfig":
        """Build WelfordConfig from policy dictionary."""
        if not raw:
            return cls()
        names = tuple(str(n) for n in raw.get("feature_names", DEFAULT_WELFORD_FEATURES))
        return cls(
            eps=max(1e-12, float(raw.get("eps", 1e-8))),
            clip_z=max(1.0, float(raw.get("clip_z", 8.0))),
            feature_names=names,
        )


@dataclass(frozen=True)
class WelfordChannelState:
    """Summary statistics accumulated for one numeric telemetry channel."""

    name: str
    count: int
    mean: float
    m2: float
    variance: float
    std: float
    min_val: float | None
    max_val: float | None
    zero_variance_flag: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize channel state to JSON-friendly dictionary."""
        return {
            "name": self.name,
            "count": self.count,
            "mean": self.mean,
            "m2": self.m2,
            "variance": self.variance,
            "std": self.std,
            "min_val": self.min_val,
            "max_val": self.max_val,
            "zero_variance_flag": self.zero_variance_flag,
        }


@dataclass(frozen=True)
class WelfordFittedModel:
    """Frozen Welford statistics fitted strictly within [ -inf, fit_cutoff_epoch ]."""

    fit_cutoff_epoch: float
    fit_cutoff_iso: str
    config_hash: str
    total_records_seen: int
    kept_historical_records: int
    skipped_future_records: int
    eps: float
    channels: dict[str, WelfordChannelState]

    def to_dict(self) -> dict[str, Any]:
        """Serialize fitted Welford model state."""
        return {
            "fit_cutoff_epoch": self.fit_cutoff_epoch,
            "fit_cutoff_iso": self.fit_cutoff_iso,
            "config_hash": self.config_hash,
            "total_records_seen": self.total_records_seen,
            "kept_historical_records": self.kept_historical_records,
            "skipped_future_records": self.skipped_future_records,
            "eps": self.eps,
            "channels": {k: v.to_dict() for k, v in self.channels.items()},
        }


@dataclass(frozen=True)
class StandardizedHeadwayResult:
    """Output of zero-variance-safe Welford standardization."""

    normalized_values: dict[str, float]
    zero_var_channels: tuple[str, ...]
    missing_channels: tuple[str, ...]
    clipped_channels: tuple[str, ...]
    fit_cutoff_iso: str
    kept_historical_records: int

    def ordered_vector(self, feature_names: tuple[str, ...]) -> tuple[float, ...]:
        """Return standardized floats aligned to the requested channel order."""
        return tuple(float(self.normalized_values.get(name, 0.0)) for name in feature_names)

    def to_dict(self) -> dict[str, Any]:
        """Serialize standardized feature result."""
        return {
            "normalized_values": dict(self.normalized_values),
            "zero_var_channels": list(self.zero_var_channels),
            "missing_channels": list(self.missing_channels),
            "clipped_channels": list(self.clipped_channels),
            "fit_cutoff_iso": self.fit_cutoff_iso,
            "kept_historical_records": self.kept_historical_records,
        }
