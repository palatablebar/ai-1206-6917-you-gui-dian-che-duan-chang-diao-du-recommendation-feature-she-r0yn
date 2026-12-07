"""Contracts for signal outage fallback multiplexing and OOD sensor rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol


class OutageTier(str, Enum):
    """Resolution tier indicating signal origin or OOD rejection."""

    LIVE_STREAM = "L1_LIVE"
    NEIGHBOR_CACHE = "L2_NEIGHBOR"
    DEPOT_BASELINE = "L3_BASELINE"
    OOD_REJECTED = "OOD_REJECTED"


DEFAULT_PHYSICAL_BOUNDS: dict[str, tuple[float, float]] = {
    "headway_sec": (15.0, 3600.0),
    "dwell_sec": (5.0, 1800.0),
    "turnout_temp_c": (-45.0, 95.0),
    "axle_voltage_v": (0.0, 60.0),
    "track_circuit_ma": (0.0, 800.0),
}


@dataclass(frozen=True)
class MuxPolicyConfig:
    """Thresholds controlling TTLs, OOD energy boundary, and sensor domain bounds."""

    live_ttl_sec: float = 90.0
    neighbor_ttl_sec: float = 600.0
    ood_energy_threshold: float = 16.0
    physical_bounds: dict[str, tuple[float, float]] = field(
        default_factory=lambda: dict(DEFAULT_PHYSICAL_BOUNDS)
    )
    enable_neighbor_borrow: bool = True
    # Reject a neighbor whose live reading deviates from its own historical baseline
    # beyond this many standard deviations on any channel (its offset cannot be trusted).
    neighbor_baseline_gate_z: float = 2.5
    # Reject a neighbor when the inter-track baseline gap itself is too wide to map safely.
    neighbor_offset_gate_z: float = 4.0
    # Shrinkage applied to the neighbor-vs-its-baseline residual when calibrating:
    # target_est = target_baseline + shrink * (neighbor_obs - neighbor_baseline).
    calibration_shrink: float = 1.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "MuxPolicyConfig":
        """Build MuxPolicyConfig from policy mapping."""
        if not raw:
            return cls()
        bounds_raw = raw.get("physical_bounds") or DEFAULT_PHYSICAL_BOUNDS
        bounds: dict[str, tuple[float, float]] = {}
        for key, pair in bounds_raw.items():
            bounds[str(key)] = (float(pair[0]), float(pair[1]))
        return cls(
            live_ttl_sec=float(raw.get("live_ttl_sec", 90.0)),
            neighbor_ttl_sec=float(raw.get("neighbor_ttl_sec", 600.0)),
            ood_energy_threshold=float(raw.get("ood_energy_threshold", 16.0)),
            physical_bounds=bounds,
            enable_neighbor_borrow=bool(raw.get("enable_neighbor_borrow", True)),
            neighbor_baseline_gate_z=float(raw.get("neighbor_baseline_gate_z", 2.5)),
            neighbor_offset_gate_z=float(raw.get("neighbor_offset_gate_z", 4.0)),
            calibration_shrink=min(1.0, max(0.0, float(raw.get("calibration_shrink", 1.0)))),
        )


@dataclass(frozen=True)
class SignalTelemetryReading:
    """Wayside balise / track-circuit telemetry snapshot for one depot track."""

    track_id: str
    observed_ts: Any
    stream_alive: bool
    headway_sec: float | None = None
    dwell_sec: float | None = None
    turnout_temp_c: float | None = None
    axle_voltage_v: float | None = None
    track_circuit_ma: float | None = None
    config_hash: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "SignalTelemetryReading":
        """Parse dictionary telemetry reading safely."""
        def _opt_float(val: Any) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                num = float(val)
                return num
            except (TypeError, ValueError):
                return None

        return cls(
            track_id=str(raw.get("track_id", "T-01")).strip().upper(),
            observed_ts=raw.get("observed_ts"),
            stream_alive=bool(raw.get("stream_alive", True)),
            headway_sec=_opt_float(raw.get("headway_sec")),
            dwell_sec=_opt_float(raw.get("dwell_sec")),
            turnout_temp_c=_opt_float(raw.get("turnout_temp_c")),
            axle_voltage_v=_opt_float(raw.get("axle_voltage_v")),
            track_circuit_ma=_opt_float(raw.get("track_circuit_ma")),
            config_hash=str(raw["config_hash"]) if raw.get("config_hash") else None,
        )

    def sensor_dict(self) -> dict[str, float | None]:
        """Return sensor readings keyed by canonical physical channel names."""
        return {
            "headway_sec": self.headway_sec,
            "dwell_sec": self.dwell_sec,
            "turnout_temp_c": self.turnout_temp_c,
            "axle_voltage_v": self.axle_voltage_v,
            "track_circuit_ma": self.track_circuit_ma,
        }


@dataclass(frozen=True)
class MuxResolutionResult:
    """Resolved track telemetry after outage tier selection and OOD verification."""

    track_id: str
    tier: OutageTier
    source_track_id: str
    resolved_features: dict[str, float]
    outage_reason: str
    ood_score: float
    ood_rejected: bool
    ood_reasons: tuple[str, ...]
    config_hash: str
    fallback_used: bool
    calibration: dict[str, Any] = field(default_factory=dict)
    neighbor_candidates: tuple[dict[str, Any], ...] = ()
    stale_sample_dropped: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize resolution outcome to JSON-ready dict."""
        return {
            "track_id": self.track_id,
            "tier": self.tier.value,
            "source_track_id": self.source_track_id,
            "resolved_features": dict(self.resolved_features),
            "outage_reason": self.outage_reason,
            "ood_score": self.ood_score,
            "ood_rejected": self.ood_rejected,
            "ood_reasons": list(self.ood_reasons),
            "config_hash": self.config_hash,
            "fallback_used": self.fallback_used,
            "calibration": dict(self.calibration),
            "neighbor_candidates": [dict(c) for c in self.neighbor_candidates],
            "stale_sample_dropped": self.stale_sample_dropped,
        }


class NeighborCacheStore(Protocol):
    """Persistence hook allowing neighbor telemetry cache to survive process restarts."""

    def save_neighbor_cache_entry(
        self,
        cache_key: str,
        track_id: str,
        config_hash: str,
        observed_ts: str,
        features: Mapping[str, float],
    ) -> None:
        """Upsert one neighbor telemetry sample keyed by config_hash and track."""
        ...

    def load_neighbor_cache_entries(self, config_hash: str) -> list[dict[str, Any]]:
        """Load all unexpired-policy-agnostic samples bound to one config_hash."""
        ...

    def purge_neighbor_cache(self, retain_config_hash: str | None) -> int:
        """Delete stored samples, optionally retaining entries of one config_hash."""
        ...
