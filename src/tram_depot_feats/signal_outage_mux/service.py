"""Three-tier signal outage multiplexer and OOD physical sensor guard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any, Mapping

from tram_depot_feats.signal_outage_mux.contracts import (
    MuxPolicyConfig,
    MuxResolutionResult,
    NeighborCacheStore,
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

_SENSOR_CHANNELS: tuple[str, ...] = tuple(_SENSOR_STD_KEYS.keys())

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


def _epoch_to_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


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


@dataclass(frozen=True)
class _NeighborCandidate:
    track_id: str
    observed_epoch: float
    age_sec: float
    eligible: bool
    rejection_reasons: tuple[str, ...]
    raw_features: dict[str, float]
    max_self_baseline_z: float
    max_offset_z: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "observed_ts": (
                _epoch_to_iso(self.observed_epoch)
                if math.isfinite(self.observed_epoch)
                else None
            ),
            "age_sec": round(self.age_sec, 3) if math.isfinite(self.age_sec) else None,
            "eligible": self.eligible,
            "rejection_reasons": list(self.rejection_reasons),
            "max_self_baseline_z": (
                round(self.max_self_baseline_z, 4)
                if math.isfinite(self.max_self_baseline_z)
                else None
            ),
            "max_offset_z": (
                round(self.max_offset_z, 4)
                if math.isfinite(self.max_offset_z)
                else None
            ),
        }


class SignalOutageMultiplexer:
    """Resolves track features across Live -> Neighbor Cache -> Depot Baseline with OOD protection."""

    def __init__(
        self,
        policy: MuxPolicyConfig | None = None,
        depot_baselines: Mapping[str, Mapping[str, float]] | None = None,
        neighbor_topology: Mapping[str, list[str] | tuple[str, ...]] | None = None,
        active_config_hash: str = "bootstrap-v3",
        cache_store: NeighborCacheStore | None = None,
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
        self._cache_store = cache_store
        # In-memory cache: (config_hash, track_id) -> (observed_epoch, features)
        self._neighbor_cache: dict[tuple[str, str], tuple[float, dict[str, float]]] = {}
        self._invalidation_count = 0
        self._stale_write_rejected_count = 0
        self._restore_neighbor_cache()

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

    @property
    def stale_write_rejected_count(self) -> int:
        """Return how many out-of-order late samples were refused instead of overwriting."""
        return self._stale_write_rejected_count

    def _cache_key(self, config_hash: str, track_id: str) -> str:
        return f"{config_hash}:{track_id}"

    def _restore_neighbor_cache(self) -> int:
        """Reload unexpired-contract neighbor samples from the persistence store on restart."""
        if self._cache_store is None:
            return 0
        restored = 0
        for row in self._cache_store.load_neighbor_cache_entries(self._active_config_hash):
            epoch = _parse_utc_epoch(row.get("observed_ts"))
            features = row.get("features") or {}
            track = str(row.get("track_id", "")).strip().upper()
            if epoch is None or not track:
                continue
            cleaned = {
                k: float(features[k])
                for k in _SENSOR_CHANNELS
                if k in features and features[k] is not None and math.isfinite(float(features[k]))
            }
            if len(cleaned) != len(_SENSOR_CHANNELS):
                continue
            key = (self._active_config_hash, track)
            existing = self._neighbor_cache.get(key)
            # Monotonic guard also applies during restore: never let an older row win.
            if existing is None or epoch > existing[0]:
                self._neighbor_cache[key] = (epoch, cleaned)
                restored += 1
        return restored

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Invalidate cached neighbor telemetry on contract/policy change.

        When a new config_hash is supplied (contract switch / rollback / restart
        rebind), rows belonging to other hashes are purged while same-hash samples
        survive and are rehydrated so an interruption recovery can keep emitting frames.
        """
        hash_changed = new_config_hash is not None and new_config_hash != self._active_config_hash
        if new_config_hash is None:
            cleared = len(self._neighbor_cache)
            self._neighbor_cache.clear()
            if self._cache_store is not None:
                self._cache_store.purge_neighbor_cache(retain_config_hash=None)
        elif hash_changed:
            cleared = len(self._neighbor_cache)
            self._neighbor_cache.clear()
            if self._cache_store is not None:
                # Drop legacy-contract rows; same-hash rows stay valid for recovery.
                self._cache_store.purge_neighbor_cache(retain_config_hash=new_config_hash)
        else:
            cleared = 0
        if new_config_hash is not None:
            self._active_config_hash = new_config_hash
            if hash_changed or cleared:
                self._restore_neighbor_cache()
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
            for channel in _SENSOR_CHANNELS
        }

    def _write_neighbor_sample(
        self,
        track_id: str,
        observed_epoch: float,
        features: Mapping[str, float],
    ) -> bool:
        """Monotonic timestamp guard: late out-of-order reports cannot replace newer samples."""
        norm_track = track_id.strip().upper()
        key = (self._active_config_hash, norm_track)
        existing = self._neighbor_cache.get(key)
        if existing is not None and observed_epoch <= existing[0]:
            self._stale_write_rejected_count += 1
            return False
        cleaned = {k: float(features[k]) for k in _SENSOR_CHANNELS}
        self._neighbor_cache[key] = (observed_epoch, cleaned)
        if self._cache_store is not None:
            self._cache_store.save_neighbor_cache_entry(
                cache_key=self._cache_key(self._active_config_hash, norm_track),
                track_id=norm_track,
                config_hash=self._active_config_hash,
                observed_ts=_epoch_to_iso(observed_epoch),
                features=cleaned,
            )
        return True

    def seed_neighbor_cache(
        self,
        track_id: str,
        observed_ts: Any,
        features: Mapping[str, float],
    ) -> bool:
        """Populate neighbor cache directly under active config_hash with monotonic guard."""
        epoch = _parse_utc_epoch(observed_ts)
        if epoch is None:
            return False
        norm_track = track_id.strip().upper()
        cleaned = {
            k: float(features[k])
            for k in _SENSOR_CHANNELS
            if k in features and features[k] is not None and math.isfinite(float(features[k]))
        }
        if len(cleaned) != len(_SENSOR_CHANNELS):
            return False
        return self._write_neighbor_sample(norm_track, epoch, cleaned)

    def _channel_std(self, baseline: Mapping[str, float], channel: str) -> float:
        std_key = _SENSOR_STD_KEYS[channel]
        return max(1.0, float(baseline.get(std_key, _DEFAULT_BASELINE[std_key])))

    def _evaluate_neighbor_candidate(
        self,
        target_track: str,
        nb_track: str,
        nb_epoch: float,
        nb_feats: Mapping[str, float],
        dec_epoch: float,
    ) -> _NeighborCandidate:
        """Apply freshness, self-baseline, and inter-track offset gates to one neighbor."""
        target_baseline = self._baseline_for_track(target_track)
        nb_baseline = self._baseline_for_track(nb_track)
        age = dec_epoch - nb_epoch
        reasons: list[str] = []
        if not (0.0 <= age <= self._policy.neighbor_ttl_sec):
            reasons.append(f"neighbor_ttl_expired[age={age:.1f}s]")

        max_self_z = 0.0
        for channel in _SENSOR_CHANNELS:
            mu = float(nb_baseline.get(channel, _DEFAULT_BASELINE[channel]))
            sigma = self._channel_std(nb_baseline, channel)
            self_z = abs(float(nb_feats[channel]) - mu) / sigma
            max_self_z = max(max_self_z, self_z)
        if max_self_z > self._policy.neighbor_baseline_gate_z:
            reasons.append(
                f"neighbor_self_baseline_gate[z={max_self_z:.2f}>{self._policy.neighbor_baseline_gate_z:.2f}]"
            )

        max_offset_z = 0.0
        for channel in _SENSOR_CHANNELS:
            nb_mu = float(nb_baseline.get(channel, _DEFAULT_BASELINE[channel]))
            tgt_mu = float(target_baseline.get(channel, _DEFAULT_BASELINE[channel]))
            sigma = self._channel_std(target_baseline, channel)
            offset_z = abs(nb_mu - tgt_mu) / sigma
            max_offset_z = max(max_offset_z, offset_z)
        if max_offset_z > self._policy.neighbor_offset_gate_z:
            reasons.append(
                f"inter_track_offset_gate[z={max_offset_z:.2f}>{self._policy.neighbor_offset_gate_z:.2f}]"
            )

        return _NeighborCandidate(
            track_id=nb_track,
            observed_epoch=nb_epoch,
            age_sec=age,
            eligible=not reasons,
            rejection_reasons=tuple(reasons),
            raw_features=dict(nb_feats),
            max_self_baseline_z=max_self_z,
            max_offset_z=max_offset_z,
        )

    def _calibrate_neighbor(
        self,
        target_track: str,
        nb_track: str,
        nb_feats: Mapping[str, float],
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Map neighbor readings onto the target track via per-channel baseline offset."""
        target_baseline = self._baseline_for_track(target_track)
        nb_baseline = self._baseline_for_track(nb_track)
        shrink = self._policy.calibration_shrink
        calibrated: dict[str, float] = {}
        offsets: dict[str, float] = {}
        for channel in _SENSOR_CHANNELS:
            tgt_mu = float(target_baseline.get(channel, _DEFAULT_BASELINE[channel]))
            nb_mu = float(nb_baseline.get(channel, _DEFAULT_BASELINE[channel]))
            raw = float(nb_feats[channel])
            offset = shrink * (raw - nb_mu)
            offsets[channel] = round(tgt_mu - nb_mu, 6)
            calibrated[channel] = tgt_mu + offset
        calibration_meta = {
            "method": "baseline_offset_shrink",
            "raw_source_track_id": nb_track,
            "shrink": shrink,
            "per_channel_baseline_offset": offsets,
        }
        return calibrated, calibration_meta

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
            for ch in _SENSOR_CHANNELS
        )
        live_fresh = (
            live_age is not None
            and 0.0 <= live_age <= self._policy.live_ttl_sec
        )

        if reading.stream_alive and not is_ood and all_live_present and live_fresh:
            resolved_live = {ch: float(sensors[ch]) for ch in _SENSOR_CHANNELS}
            accepted = self._write_neighbor_sample(track, float(obs_epoch), resolved_live)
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
                stale_sample_dropped=not accepted,
            )

        outage_reason = (
            "ood_sensor_rejected" if is_ood
            else ("stream_offline" if not reading.stream_alive else (
                "future_or_missing_timestamp" if (live_age is None or live_age < 0.0)
                else ("live_heartbeat_expired" if not live_fresh else "incomplete_live_channels")
            ))
        )

        # Tier 2: gated, calibrated neighbor track cache under matching active_config_hash
        candidate_evals: list[_NeighborCandidate] = []
        best_eligible: _NeighborCandidate | None = None
        if dec_epoch is not None and self._policy.enable_neighbor_borrow:
            for nb_track in self._topology.get(track, ()):
                cached = self._neighbor_cache.get((self._active_config_hash, nb_track))
                if cached is None:
                    candidate_evals.append(
                        _NeighborCandidate(
                            track_id=nb_track,
                            observed_epoch=float("nan"),
                            age_sec=float("nan"),
                            eligible=False,
                            rejection_reasons=("no_cached_sample",),
                            raw_features={},
                            max_self_baseline_z=float("nan"),
                            max_offset_z=float("nan"),
                        )
                    )
                    continue
                nb_epoch, nb_feats = cached
                cand = self._evaluate_neighbor_candidate(
                    target_track=track,
                    nb_track=nb_track,
                    nb_epoch=nb_epoch,
                    nb_feats=nb_feats,
                    dec_epoch=dec_epoch,
                )
                candidate_evals.append(cand)
                if cand.eligible and (best_eligible is None or nb_epoch > best_eligible.observed_epoch):
                    best_eligible = cand

        candidate_payload = tuple(c.to_dict() for c in candidate_evals)

        if best_eligible is not None:
            calibrated_feats, calibration_meta = self._calibrate_neighbor(
                target_track=track,
                nb_track=best_eligible.track_id,
                nb_feats=best_eligible.raw_features,
            )
            calibration_meta["selected_track_id"] = best_eligible.track_id
            calibration_meta["candidate_age_sec"] = round(best_eligible.age_sec, 3)
            return MuxResolutionResult(
                track_id=track,
                tier=OutageTier.NEIGHBOR_CACHE,
                source_track_id=best_eligible.track_id,
                resolved_features=calibrated_feats,
                outage_reason=outage_reason,
                ood_score=ood_energy,
                ood_rejected=is_ood,
                ood_reasons=ood_reasons,
                config_hash=self._active_config_hash,
                fallback_used=True,
                calibration=calibration_meta,
                neighbor_candidates=candidate_payload,
            )

        neighbor_reason = outage_reason
        if not self._policy.enable_neighbor_borrow:
            neighbor_reason = "neighbor_borrow_disabled"
        elif candidate_evals and all(not c.eligible for c in candidate_evals):
            neighbor_reason = "neighbor_gate_rejected"

        # Tier 3: Depot historical baseline fallback
        return MuxResolutionResult(
            track_id=track,
            tier=OutageTier.DEPOT_BASELINE,
            source_track_id=f"BASELINE:{track}",
            resolved_features=baseline_feats,
            outage_reason=neighbor_reason,
            ood_score=ood_energy,
            ood_rejected=is_ood,
            ood_reasons=ood_reasons,
            config_hash=self._active_config_hash,
            fallback_used=True,
            neighbor_candidates=candidate_payload,
        )
