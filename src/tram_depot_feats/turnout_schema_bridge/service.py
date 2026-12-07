"""Cross-version v1->v2->v3 interlocking schema translation, binning, and cache control."""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

from tram_depot_feats.turnout_schema_bridge.contracts import (
    SUPPORTED_VERSIONS,
    CanonicalInterlockingFeatures,
    InterlockingPayload,
    SchemaCacheMismatchError,
    SchemaPolicyConfig,
    UnsupportedSchemaVersionError,
)


_SPEED_BAND_TO_KPH: dict[str, float] = {
    "CREEP_10": 10.0,
    "YARD_15": 15.0,
    "LOW_25": 25.0,
    "MED_35": 35.0,
    "MAIN_45": 45.0,
    "EXPRESS_60": 60.0,
}

_V1_POSITION_MAP: dict[int, float] = {
    0: 0.0,  # normal
    1: 1.0,  # reverse
    2: 0.5,  # mid / transition
}

_TEXT_POSITION_MAP: dict[str, float] = {
    "NORMAL": 0.0,
    "N": 0.0,
    "REVERSE": 1.0,
    "R": 1.0,
    "MID": 0.5,
    "TRANSITION": 0.5,
    "OUT_OF_CORRESPONDENCE": 0.5,
}


def map_turnout_position(raw_pos: Any) -> tuple[float, bool]:
    """Translate v1 integer or v2/v3 symbolic turnout positions into [0.0, 1.0]."""
    if isinstance(raw_pos, bool):
        return (1.0 if raw_pos else 0.0), True
    if isinstance(raw_pos, (int, float)):
        code = int(raw_pos)
        if code in _V1_POSITION_MAP:
            return _V1_POSITION_MAP[code], False
        return 0.5, True
    text = str(raw_pos or "").strip().upper()
    if text.isdigit():
        code = int(text)
        if code in _V1_POSITION_MAP:
            return _V1_POSITION_MAP[code], False
    if text in _TEXT_POSITION_MAP:
        return _TEXT_POSITION_MAP[text], False
    return 0.5, True


def map_aspect_severity(
    aspect: str,
    severity_table: Mapping[str, float],
) -> tuple[float, bool]:
    """Map v1/v2/v3 signal aspect codes to calibrated severity in [0.0, 1.0]."""
    key = str(aspect or "").strip().upper()
    if key in severity_table:
        return float(severity_table[key]), False
    return 1.0, True


def compute_speed_bin(
    speed_kph: float,
    edges: tuple[float, ...],
) -> int:
    """Assign speed_kph into deterministic ordered bin index [0, len(edges)]."""
    if not edges:
        return 0
    for idx, edge in enumerate(edges):
        if speed_kph <= edge:
            return idx
    return len(edges)


def _deterministic_track_bucket(track_id: str, num_buckets: int) -> int:
    digest = hashlib.sha256(track_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % max(1, num_buckets)


class TurnoutSchemaBridge:
    """Translates v1/v2/v3 interlocking records to canonical v3 features with hash-scoped cache."""

    def __init__(
        self,
        policy: SchemaPolicyConfig | None = None,
        active_config_hash: str = "bootstrap-v3",
    ) -> None:
        self._policy = policy or SchemaPolicyConfig()
        self._active_config_hash = active_config_hash
        self._cache: dict[tuple[str, str, str], CanonicalInterlockingFeatures] = {}
        self._invalidation_count = 0

    @property
    def active_config_hash(self) -> str:
        """Return currently bound policy config_hash."""
        return self._active_config_hash

    @property
    def cache_size(self) -> int:
        """Return number of cached schema bridge outputs."""
        return len(self._cache)

    @property
    def invalidation_count(self) -> int:
        """Return cumulative number of cache invalidations."""
        return self._invalidation_count

    def update_policy(self, policy: SchemaPolicyConfig, new_config_hash: str) -> int:
        """Replace schema policy and invalidate stale cached feature translations."""
        self._policy = policy
        return self.invalidate_cache(new_config_hash=new_config_hash)

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Purge cached schema translations and bind new active config_hash."""
        cleared = len(self._cache)
        self._cache.clear()
        if new_config_hash:
            self._active_config_hash = new_config_hash
        self._invalidation_count += 1
        return cleared

    def verify_config_hash(self, payload_hash: str | None, strict: bool = True) -> None:
        """Ensure payload config_hash matches active policy hash when provided."""
        if payload_hash is None or not payload_hash.strip():
            return
        if payload_hash.strip() != self._active_config_hash:
            if strict:
                raise SchemaCacheMismatchError(
                    f"payload config_hash={payload_hash!r} does not match active={self._active_config_hash!r}"
                )

    def _upgrade_v1_to_v2(self, payload: InterlockingPayload) -> tuple[InterlockingPayload, list[str]]:
        warnings: list[str] = []
        v1_pos_names = {0: "NORMAL", 1: "REVERSE", 2: "MID"}
        v1_aspect_names = {"R": "STOP", "Y": "CAUTION", "G": "PROCEED"}
        pos_norm = v1_pos_names.get(int(payload.turnout_position), str(payload.turnout_position)) \
            if isinstance(payload.turnout_position, (int, float)) or str(payload.turnout_position).isdigit() \
            else str(payload.turnout_position)
        aspect_norm = v1_aspect_names.get(payload.aspect_signal, payload.aspect_signal)
        speed_val = payload.speed_limit_kph if payload.speed_limit_kph is not None else 25.0
        if payload.speed_limit_kph is None:
            warnings.append("v1_missing_speed_limit_defaulted_25")
        if speed_val <= 15.0:
            band = "YARD_15"
        elif speed_val <= 25.0:
            band = "LOW_25"
        elif speed_val <= 40.0:
            band = "MED_35"
        else:
            band = "MAIN_45"
        upgraded = InterlockingPayload(
            schema_version="v2",
            track_id=payload.track_id,
            turnout_position=pos_norm,
            occupancy_code=payload.occupancy_code,
            aspect_signal=aspect_norm,
            route_locked=payload.route_locked,
            speed_limit_kph=speed_val,
            speed_band=band,
            shunt_mode=aspect_norm == "SHUNT",
            axle_counter_delta=0,
            config_hash=payload.config_hash,
        )
        warnings.append("bridged_v1_to_v2")
        return upgraded, warnings

    def _upgrade_v2_to_v3(self, payload: InterlockingPayload) -> tuple[InterlockingPayload, list[str]]:
        warnings: list[str] = []
        speed_val = payload.speed_limit_kph
        if speed_val is None:
            if payload.speed_band and payload.speed_band in _SPEED_BAND_TO_KPH:
                speed_val = _SPEED_BAND_TO_KPH[payload.speed_band]
            else:
                speed_val = 25.0
                warnings.append("v2_unknown_speed_band_defaulted_25")
        shunt_flag = payload.shunt_mode if payload.shunt_mode is not None else (payload.aspect_signal == "SHUNT")
        axle_delta = payload.axle_counter_delta if payload.axle_counter_delta is not None else 0
        if payload.axle_counter_delta is None:
            warnings.append("v2_missing_axle_delta_defaulted_0")
        upgraded = InterlockingPayload(
            schema_version="v3",
            track_id=payload.track_id,
            turnout_position=payload.turnout_position,
            occupancy_code=payload.occupancy_code,
            aspect_signal=payload.aspect_signal,
            route_locked=payload.route_locked,
            speed_limit_kph=speed_val,
            speed_band=payload.speed_band,
            shunt_mode=shunt_flag,
            axle_counter_delta=axle_delta,
            config_hash=payload.config_hash,
        )
        warnings.append("bridged_v2_to_v3")
        return upgraded, warnings

    def bridge_to_canonical(
        self,
        raw_payload: InterlockingPayload | Mapping[str, Any],
        strict_hash: bool = True,
    ) -> CanonicalInterlockingFeatures:
        """Translate v1/v2/v3 payload into canonical v3 features and cache under active config_hash."""
        payload = (
            raw_payload
            if isinstance(raw_payload, InterlockingPayload)
            else InterlockingPayload.from_mapping(raw_payload)
        )
        if payload.schema_version not in SUPPORTED_VERSIONS:
            raise UnsupportedSchemaVersionError(f"unsupported schema_version: {payload.schema_version!r}")

        self.verify_config_hash(payload.config_hash, strict=strict_hash)
        cache_key = (
            self._active_config_hash,
            payload.schema_version,
            f"{payload.track_id}|{payload.turnout_position}|{payload.occupancy_code}|"
            f"{payload.aspect_signal}|{payload.route_locked}|{payload.speed_limit_kph}|"
            f"{payload.speed_band}|{payload.shunt_mode}|{payload.axle_counter_delta}",
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            return CanonicalInterlockingFeatures(
                source_version=cached.source_version,
                target_version=cached.target_version,
                config_hash=cached.config_hash,
                track_id=cached.track_id,
                track_bucket=cached.track_bucket,
                position_code=cached.position_code,
                aspect_severity=cached.aspect_severity,
                lock_integrity=cached.lock_integrity,
                speed_bin=cached.speed_bin,
                speed_kph_aligned=cached.speed_kph_aligned,
                axle_balance_bin=cached.axle_balance_bin,
                shunt_flag=cached.shunt_flag,
                compatibility_warnings=cached.compatibility_warnings,
                cache_hit=True,
            )

        warnings: list[str] = []
        current = payload
        if current.schema_version == "v1":
            current, w1 = self._upgrade_v1_to_v2(current)
            warnings.extend(w1)
        if current.schema_version == "v2":
            current, w2 = self._upgrade_v2_to_v3(current)
            warnings.extend(w2)

        pos_code, pos_unknown = map_turnout_position(current.turnout_position)
        if pos_unknown:
            warnings.append("unknown_turnout_position_fallback")
        severity, aspect_unknown = map_aspect_severity(
            current.aspect_signal, self._policy.severity_lookup()
        )
        if aspect_unknown:
            warnings.append("unknown_aspect_signal_fallback_stop")

        speed_kph = float(current.speed_limit_kph if current.speed_limit_kph is not None else 25.0)
        speed_bin = compute_speed_bin(speed_kph, self._policy.speed_bin_edges_kph)
        lock_integrity = 1.0 if (current.route_locked and current.occupancy_code == 0) else (
            0.5 if current.route_locked else 0.0
        )
        axle_delta = abs(int(current.axle_counter_delta or 0))
        axle_balance_bin = 1.0 if axle_delta == 0 else (0.5 if axle_delta <= 2 else 0.0)
        shunt_flag = 1.0 if current.shunt_mode else 0.0
        track_bucket = _deterministic_track_bucket(current.track_id, self._policy.track_buckets)

        result = CanonicalInterlockingFeatures(
            source_version=payload.schema_version,
            target_version="v3",
            config_hash=self._active_config_hash,
            track_id=current.track_id,
            track_bucket=track_bucket,
            position_code=pos_code,
            aspect_severity=severity,
            lock_integrity=lock_integrity,
            speed_bin=speed_bin,
            speed_kph_aligned=speed_kph,
            axle_balance_bin=axle_balance_bin,
            shunt_flag=shunt_flag,
            compatibility_warnings=tuple(warnings),
            cache_hit=False,
        )
        self._cache[cache_key] = result
        return result
