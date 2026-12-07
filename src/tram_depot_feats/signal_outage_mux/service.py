"""Three-tier signal outage multiplexer and OOD physical sensor guard."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Mapping

from tram_depot_feats.signal_outage_mux.contracts import (
    MuxPolicyConfig,
    MuxResolutionResult,
    OutageTier,
    SignalTelemetryReading,
)


_SENSOR_STD_KEYS: dict[str, str] = {
    "headway_sec": "headway_std",
    "dwell_sec": "dwell_std",
    "turnout_temp_c": "temp_std",
    "axle_voltage_v": "voltage_std",
    "track_circuit_ma": "current_std",
}

_DEFAULT_BASELINE: dict[str, float] = {
    "headway_sec": 325.0,
    "dwell_sec": 47.0,
    "turnout_temp_c": 22.0,
    "axle_voltage_v": 24.0,
    "track_circuit_ma": 310.0,
    "headway_std": 30.0,
    "dwell_std": 7.0,
    "temp_std": 8.0,
    "voltage_std": 2.5,
    "current_std": 40.0,
}


def _parse_utc_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def assess_sensor_ood(
    reading: SignalTelemetryReading,
    baseline: Mapping[str, float],
    policy: MuxPolicyConfig,
) -> tuple[bool, float, tuple[str, ...]]:
    """Evaluate physical bounds and diagonal Mahalanobis energy to detect OOD sensors."""
    reasons: list[str] = []
    squared_z: list[float] = []
    sensors = reading.sensor_dict()

    for channel, val in sensors.items():
        if val is None:
            continue
        if not math.isfinite(val):
            reasons.append(f"{channel}:non_finite")
            continue
        if val in (-999.0, -9999.0):
            reasons.append(f"{channel}:null_sentinel_{val}")
            continue
        bounds = policy.physical_bounds.get(channel)
        if bounds is not None:
            lo, hi = bounds
            if val < lo or val > hi:
                reasons.append(f"{channel}:out_of_bounds[{lo},{hi}]={val}")
        mu = float(baseline.get(channel, _DEFAULT_BASELINE[channel]))
        std_key = _SENSOR_STD_KEYS[channel]
        sigma = max(1.0, float(baseline.get(std_key, _DEFAULT_BASELINE[std_key])))
        squared_z.append(((val - mu) / sigma) ** 2)

    energy = (sum(squared_z) / len(squared_z)) if squared_z else 0.0
    if energy > policy.ood_energy_threshold:
        reasons.append(f"mahalanobis_energy={energy:.2f}>{policy.ood_energy_threshold:.2f}")

    return bool(reasons), energy, tuple(reasons)


class SignalOutageMultiplexer:
    """Resolves track features across Live -> Neighbor Cache -> Depot Baseline with OOD protection."""

    def __init__(
        self,
        policy: MuxPolicyConfig | None = None,
        depot_baselines: Mapping[str, Mapping[str, float]] | None = None,
        neighbor_topology: Mapping[str, list[str] | tuple[str, ...]] | None = None,
        active_config_hash: str = "bootstrap-v3",
    ) -> None:
        self._policy = policy or MuxPolicyConfig()
        self._baselines: dict[str, dict[str, float]] = {
            "DEFAULT": dict(_DEFAULT_BASELINE)
        }
        if depot_baselines:
            for track_id, stats in depot_baselines.items():
                self._baselines[str(track_id).upper()] = {
                    str(k): float(v) for k, v in stats.items()
                }
        self._topology: dict[str, tuple[str, ...]] = {}
        if neighbor_topology:
            for track_id, neighbors in neighbor_topology.items():
                self._topology[str(track_id).upper()] = tuple(
                    str(n).upper() for n in neighbors
                )
        self._active_config_hash = active_config_hash
        self._neighbor_cache: dict[tuple[str, str], tuple[float, dict[str, float]]] = {}
        self._invalidation_count = 0

    @property
    def active_config_hash(self) -> str:
        """Return currently bound policy config_hash."""
        return self._active_config_hash

    @property
    def neighbor_cache_size(self) -> int:
        """Return active cached neighbor track entries."""
        return len(self._neighbor_cache)

    @property
    def invalidation_count(self) -> int:
        """Return number of config_hash cache invalidations."""
        return self._invalidation_count

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Invalidate all cached neighbor telemetry on contract/policy change."""
        cleared = len(self._neighbor_cache)
        self._neighbor_cache.clear()
        if new_config_hash:
            self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def _baseline_for_track(self, track_id: str) -> dict[str, float]:
        base = dict(self._baselines.get("DEFAULT", _DEFAULT_BASELINE))
        specific = self._baselines.get(track_id.upper())
        if specific:
            base.update(specific)
        return base

    def _clean_baseline_features(self, track_id: str) -> dict[str, float]:
        base = self._baseline_for_track(track_id)
        return {
            channel: float(base.get(channel, _DEFAULT_BASELINE[channel]))
            for channel in _SENSOR_STD_KEYS
        }

    def seed_neighbor_cache(
        self,
        track_id: str,
        observed_ts: Any,
        features: Mapping[str, float],
    ) -> None:
        """Populate neighbor cache directly under active config_hash."""
        epoch = _parse_utc_epoch(observed_ts)
        if epoch is None:
            return
        norm_track = track_id.strip().upper()
        cleaned = {
            k: float(features[k])
            for k in _SENSOR_STD_KEYS
            if k in features and features[k] is not None and math.isfinite(float(features[k]))
        }
        if len(cleaned) == len(_SENSOR_STD_KEYS):
            self._neighbor_cache[(self._active_config_hash, norm_track)] = (epoch, cleaned)

    def resolve_signal(
        self,
        raw_reading: SignalTelemetryReading | Mapping[str, Any],
        decision_ts: Any,
        reject_ood_strictly: bool = True,
    ) -> MuxResolutionResult:
        """Resolve telemetry features via L1 Live -> L2 Neighbor -> L3 Depot Baseline."""
        reading = (
            raw_reading
            if isinstance(raw_reading, SignalTelemetryReading)
            else SignalTelemetryReading.from_mapping(raw_reading)
        )
        track = reading.track_id.upper()
        baseline_map = self._baseline_for_track(track)
        baseline_feats = self._clean_baseline_features(track)
        dec_epoch = _parse_utc_epoch(decision_ts)
        obs_epoch = _parse_utc_epoch(reading.observed_ts)

        if reading.config_hash and reading.config_hash != self._active_config_hash:
            return MuxResolutionResult(
                track_id=track,
                tier=OutageTier.DEPOT_BASELINE,
                source_track_id=f"BASELINE:{track}",
                resolved_features=baseline_feats,
                outage_reason="stale_config_hash_fallback_baseline",
                ood_score=0.0,
                ood_rejected=False,
                ood_reasons=(),
                config_hash=self._active_config_hash,
                fallback_used=True,
            )

        is_ood, ood_energy, ood_reasons = assess_sensor_ood(reading, baseline_map, self._policy)
        if reading.stream_alive and is_ood:
            if reject_ood_strictly:
                return MuxResolutionResult(
                    track_id=track,
                    tier=OutageTier.OOD_REJECTED,
                    source_track_id=track,
                    resolved_features=baseline_feats,
                    outage_reason="ood_sensor_rejected",
                    ood_score=ood_energy,
                    ood_rejected=True,
                    ood_reasons=ood_reasons,
                    config_hash=self._active_config_hash,
                    fallback_used=True,
                )

        live_age = (
            (dec_epoch - obs_epoch)
            if (dec_epoch is not None and obs_epoch is not None)
            else None
        )
        sensors = reading.sensor_dict()
        all_live_present = all(
            sensors[ch] is not None and math.isfinite(float(sensors[ch]))
            for ch in _SENSOR_STD_KEYS
        )
        live_fresh = (
            live_age is not None
            and 0.0 <= live_age <= self._policy.live_ttl_sec
        )

        if reading.stream_alive and not is_ood and all_live_present and live_fresh:
            resolved_live = {ch: float(sensors[ch]) for ch in _SENSOR_STD_KEYS}
            self._neighbor_cache[(self._active_config_hash, track)] = (obs_epoch, resolved_live)
            return MuxResolutionResult(
                track_id=track,
                tier=OutageTier.LIVE_STREAM,
                source_track_id=track,
                resolved_features=resolved_live,
                outage_reason="nominal",
                ood_score=ood_energy,
                ood_rejected=False,
                ood_reasons=(),
                config_hash=self._active_config_hash,
                fallback_used=False,
            )

        outage_reason = (
            "ood_sensor_rejected" if is_ood
            else ("stream_offline" if not reading.stream_alive else (
                "future_or_missing_timestamp" if (live_age is None or live_age < 0.0)
                else ("live_heartbeat_expired" if not live_fresh else "incomplete_live_channels")
            ))
        )

        # Tier 2: Neighbor track cache under matching active_config_hash
        best_neighbor: tuple[float, str, dict[str, float]] | None = None
        if dec_epoch is not None:
            for nb_track in self._topology.get(track, ()):
                cached = self._neighbor_cache.get((self._active_config_hash, nb_track))
                if cached is None:
                    continue
                nb_epoch, nb_feats = cached
                nb_age = dec_epoch - nb_epoch
                if 0.0 <= nb_age <= self._policy.neighbor_ttl_sec:
                    if best_neighbor is None or nb_epoch > best_neighbor[0]:
                        best_neighbor = (nb_epoch, nb_track, dict(nb_feats))

        if best_neighbor is not None:
            _, nb_track, nb_feats = best_neighbor
            return MuxResolutionResult(
                track_id=track,
                tier=OutageTier.NEIGHBOR_CACHE,
                source_track_id=nb_track,
                resolved_features=nb_feats,
                outage_reason=outage_reason,
                ood_score=ood_energy,
                ood_rejected=is_ood,
                ood_reasons=ood_reasons,
                config_hash=self._active_config_hash,
                fallback_used=True,
            )

        # Tier 3: Depot historical baseline fallback
        return MuxResolutionResult(
            track_id=track,
            tier=OutageTier.DEPOT_BASELINE,
            source_track_id=f"BASELINE:{track}",
            resolved_features=baseline_feats,
            outage_reason=outage_reason,
            ood_score=ood_energy,
            ood_rejected=is_ood,
            ood_reasons=ood_reasons,
            config_hash=self._active_config_hash,
            fallback_used=True,
        )
