"""Contracts and data structures for tram depot turnaround stream guarding."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


DEFAULT_FUTURE_FIELDS: tuple[str, ...] = (
    "future_on_time_rate",
    "realized_punctuality_label",
    "next_departure_delay_sec",
    "post_dispatch_on_time",
    "actual_departure_ts",
    "downstream_headway_label",
)

DEFAULT_NULL_SENTINELS: tuple[Any, ...] = (
    "",
    "N/A",
    "NA",
    "null",
    "NULL",
    "None",
    "--",
    "-",
    -999,
    -999.0,
    -9999,
    -9999.0,
)


class TramIdentifierError(ValueError):
    """Raised when a tram identifier is empty or resolves to a sentinel token."""


@dataclass(frozen=True)
class StreamGuardConfig:
    """Configuration controlling temporal cutoff, label stripping, and sentinel handling."""

    max_lookback_sec: float = 7200.0
    strip_future_fields: tuple[str, ...] = DEFAULT_FUTURE_FIELDS
    null_sentinels: tuple[Any, ...] = DEFAULT_NULL_SENTINELS
    min_headway_sec: float = 10.0
    max_headway_sec: float = 7200.0
    min_dwell_sec: float = 0.0
    max_dwell_sec: float = 3600.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "StreamGuardConfig":
        """Build StreamGuardConfig safely from a policy dictionary."""
        if not raw:
            return cls()
        future_fields = tuple(raw.get("strip_future_fields", DEFAULT_FUTURE_FIELDS))
        sentinels = tuple(raw.get("null_sentinels", DEFAULT_NULL_SENTINELS))
        return cls(
            max_lookback_sec=float(raw.get("max_lookback_sec", 7200.0)),
            strip_future_fields=future_fields,
            null_sentinels=sentinels,
            min_headway_sec=float(raw.get("min_headway_sec", 10.0)),
            max_headway_sec=float(raw.get("max_headway_sec", 7200.0)),
            min_dwell_sec=float(raw.get("min_dwell_sec", 0.0)),
            max_dwell_sec=float(raw.get("max_dwell_sec", 3600.0)),
        )


@dataclass(frozen=True)
class RawTurnaroundEvent:
    """Cleaned turnaround telemetry event guaranteed to precede decision_ts."""

    tram_id: str
    depot_track: str
    event_ts_epoch: float
    event_ts_iso: str
    event_kind: str
    headway_sec: float | None
    dwell_sec: float | None
    turnaround_sec: float | None
    turnout_state: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardedStreamSnapshot:
    """Aggregated causal feature snapshot produced for one tram at decision_ts."""

    tram_id: str
    depot_track: str
    decision_ts_epoch: float
    decision_ts_iso: str
    kept_events: tuple[RawTurnaroundEvent, ...]
    dropped_future_count: int
    dropped_stale_count: int
    stripped_label_fields: tuple[str, ...]
    sanitized_null_count: int
    latest_headway_sec: float | None
    mean_dwell_sec: float | None
    mean_turnaround_sec: float | None
    turnaround_count: int
    last_event_age_sec: float | None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize causal snapshot to a JSON-compatible dictionary."""
        return {
            "tram_id": self.tram_id,
            "depot_track": self.depot_track,
            "decision_ts_epoch": self.decision_ts_epoch,
            "decision_ts_iso": self.decision_ts_iso,
            "kept_event_count": len(self.kept_events),
            "dropped_future_count": self.dropped_future_count,
            "dropped_stale_count": self.dropped_stale_count,
            "stripped_label_fields": list(self.stripped_label_fields),
            "sanitized_null_count": self.sanitized_null_count,
            "latest_headway_sec": self.latest_headway_sec,
            "mean_dwell_sec": self.mean_dwell_sec,
            "mean_turnaround_sec": self.mean_turnaround_sec,
            "turnaround_count": self.turnaround_count,
            "last_event_age_sec": self.last_event_age_sec,
            "warnings": list(self.warnings),
        }
