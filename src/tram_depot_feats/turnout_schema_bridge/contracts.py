"""Contracts and data structures for v1->v2->v3 interlocking schema bridging."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


SUPPORTED_VERSIONS: tuple[str, ...] = ("v1", "v2", "v3")


class UnsupportedSchemaVersionError(ValueError):
    """Raised when an interlocking payload specifies an unknown schema version."""


class SchemaCacheMismatchError(RuntimeError):
    """Raised when payload or caller config_hash conflicts with active schema policy."""


@dataclass(frozen=True)
class SchemaPolicyConfig:
    """Configuration defining speed bin edges, track buckets, and aspect severity weights."""

    speed_bin_edges_kph: tuple[float, ...] = (0.0, 15.0, 25.0, 40.0, 60.0)
    track_buckets: int = 16
    aspect_severity_map: tuple[tuple[str, float], ...] = (
        ("STOP", 1.0),
        ("R", 1.0),
        ("RED", 1.0),
        ("SHUNT", 0.7),
        ("CAUTION", 0.45),
        ("Y", 0.45),
        ("YELLOW", 0.45),
        ("PROCEED", 0.0),
        ("G", 0.0),
        ("GREEN", 0.0),
    )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "SchemaPolicyConfig":
        """Construct SchemaPolicyConfig from a policy mapping."""
        if not raw:
            return cls()
        edges = tuple(float(x) for x in raw.get("speed_bin_edges_kph", (0.0, 15.0, 25.0, 40.0, 60.0)))
        sev_raw = raw.get("aspect_severity_map")
        if isinstance(sev_raw, Mapping):
            sev_pairs = tuple((str(k).upper(), float(v)) for k, v in sev_raw.items())
        else:
            sev_pairs = cls.aspect_severity_map
        return cls(
            speed_bin_edges_kph=edges,
            track_buckets=max(1, int(raw.get("track_buckets", 16))),
            aspect_severity_map=sev_pairs,
        )

    def severity_lookup(self) -> dict[str, float]:
        """Return uppercase aspect name to severity mapping."""
        return dict(self.aspect_severity_map)


@dataclass(frozen=True)
class InterlockingPayload:
    """Raw interlocking telemetry record in v1, v2, or v3 schema format."""

    schema_version: str
    track_id: str
    turnout_position: Any
    occupancy_code: int
    aspect_signal: str
    route_locked: bool
    speed_limit_kph: float | None = None
    speed_band: str | None = None
    shunt_mode: bool | None = None
    axle_counter_delta: int | None = None
    config_hash: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "InterlockingPayload":
        """Parse a dictionary payload into a typed InterlockingPayload."""
        raw_speed = raw.get("speed_limit_kph")
        speed_val = float(raw_speed) if raw_speed is not None else None
        raw_axle = raw.get("axle_counter_delta")
        axle_val = int(raw_axle) if raw_axle is not None else None
        raw_shunt = raw.get("shunt_mode")
        shunt_val = bool(raw_shunt) if raw_shunt is not None else None
        return cls(
            schema_version=str(raw.get("schema_version", "v3")).strip().lower(),
            track_id=str(raw.get("track_id", "T-01")).strip().upper(),
            turnout_position=raw.get("turnout_position", "NORMAL"),
            occupancy_code=int(raw.get("occupancy_code", 0)),
            aspect_signal=str(raw.get("aspect_signal", "PROCEED")).strip().upper(),
            route_locked=bool(raw.get("route_locked", False)),
            speed_limit_kph=speed_val,
            speed_band=str(raw["speed_band"]).strip().upper() if raw.get("speed_band") else None,
            shunt_mode=shunt_val,
            axle_counter_delta=axle_val,
            config_hash=str(raw["config_hash"]) if raw.get("config_hash") else None,
        )


@dataclass(frozen=True)
class CanonicalInterlockingFeatures:
    """Canonical v3-aligned interlocking feature vector."""

    source_version: str
    target_version: str
    config_hash: str
    track_id: str
    track_bucket: int
    position_code: float
    aspect_severity: float
    lock_integrity: float
    speed_bin: int
    speed_kph_aligned: float
    axle_balance_bin: float
    shunt_flag: float
    compatibility_warnings: tuple[str, ...] = ()
    cache_hit: bool = False

    def as_vector(self) -> tuple[float, ...]:
        """Return ordered numeric feature vector for downstream aggregation."""
        return (
            self.position_code,
            self.aspect_severity,
            self.lock_integrity,
            float(self.speed_bin),
            self.axle_balance_bin,
            self.shunt_flag,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert canonical features to JSON-ready dict."""
        return {
            "source_version": self.source_version,
            "target_version": self.target_version,
            "config_hash": self.config_hash,
            "track_id": self.track_id,
            "track_bucket": self.track_bucket,
            "position_code": self.position_code,
            "aspect_severity": self.aspect_severity,
            "lock_integrity": self.lock_integrity,
            "speed_bin": self.speed_bin,
            "speed_kph_aligned": self.speed_kph_aligned,
            "axle_balance_bin": self.axle_balance_bin,
            "shunt_flag": self.shunt_flag,
            "compatibility_warnings": list(self.compatibility_warnings),
            "cache_hit": self.cache_hit,
        }
