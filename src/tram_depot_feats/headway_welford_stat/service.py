"""Single-pass Welford variance estimation and zero-variance-safe standardization."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Iterable, Mapping

from tram_depot_feats.headway_welford_stat.contracts import (
    DEFAULT_WELFORD_FEATURES,
    StandardizedHeadwayResult,
    WelfordChannelState,
    WelfordConfig,
    WelfordFittedModel,
)


def _parse_epoch_utc(value: Any) -> tuple[float, str]:
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"non-finite epoch: {value!r}")
        dt = datetime.fromtimestamp(fval, tz=timezone.utc)
        return fval, dt.isoformat().replace("+00:00", "Z")
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp(), dt.isoformat().replace("+00:00", "Z")


def _extract_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        stripped = value.strip().lower()
        if not stripped or stripped in {"n/a", "na", "null", "none", "--", "-"}:
            return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num in (-999.0, -9999.0):
        return None
    return num


class RunningWelfordAccumulator:
    """Single-pass Welford online mean/variance accumulator stable under large offsets."""

    def __init__(self, name: str, eps: float = 1e-8) -> None:
        self.name = name
        self.eps = max(1e-12, float(eps))
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.min_val: float | None = None
        self.max_val: float | None = None

    def update(self, value: float) -> None:
        """Incorporate one finite observation using Chan/Welford recurrence."""
        if not math.isfinite(value):
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 = max(0.0, self.m2 + delta * delta2)
        if self.min_val is None or value < self.min_val:
            self.min_val = value
        if self.max_val is None or value > self.max_val:
            self.max_val = value

    def finalize(self) -> WelfordChannelState:
        """Produce immutable WelfordChannelState with zero-variance guard."""
        if self.count < 2:
            return WelfordChannelState(
                name=self.name,
                count=self.count,
                mean=self.mean if self.count == 1 else 0.0,
                m2=0.0,
                variance=0.0,
                std=0.0,
                min_val=self.min_val,
                max_val=self.max_val,
                zero_variance_flag=True,
            )
        variance = max(0.0, self.m2 / self.count)
        std = math.sqrt(variance)
        zero_flag = variance <= (self.eps * self.eps) or std <= self.eps
        return WelfordChannelState(
            name=self.name,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=variance,
            std=std,
            min_val=self.min_val,
            max_val=self.max_val,
            zero_variance_flag=zero_flag,
        )


def merge_welford_states(
    state_a: WelfordChannelState,
    state_b: WelfordChannelState,
    eps: float = 1e-8,
) -> WelfordChannelState:
    """Merge two disjoint Welford channel states using parallel Chan update."""
    if state_a.name != state_b.name:
        raise ValueError(f"channel mismatch: {state_a.name!r} vs {state_b.name!r}")
    if state_a.count == 0:
        return state_b
    if state_b.count == 0:
        return state_a
    n_a = state_a.count
    n_b = state_b.count
    n_total = n_a + n_b
    delta = state_b.mean - state_a.mean
    mean_combined = state_a.mean + delta * (n_b / n_total)
    m2_combined = max(0.0, state_a.m2 + state_b.m2 + (delta * delta) * (n_a * n_b / n_total))
    variance = max(0.0, m2_combined / n_total)
    std = math.sqrt(variance)
    min_candidates = [x for x in (state_a.min_val, state_b.min_val) if x is not None]
    max_candidates = [x for x in (state_a.max_val, state_b.max_val) if x is not None]
    zero_flag = n_total < 2 or variance <= (eps * eps) or std <= eps
    return WelfordChannelState(
        name=state_a.name,
        count=n_total,
        mean=mean_combined,
        m2=m2_combined,
        variance=variance,
        std=std,
        min_val=min(min_candidates) if min_candidates else None,
        max_val=max(max_candidates) if max_candidates else None,
        zero_variance_flag=zero_flag,
    )


def fit_historical_window(
    records: Iterable[Mapping[str, Any]],
    fit_cutoff_ts: Any,
    config: WelfordConfig | None = None,
    config_hash: str = "bootstrap-v3",
    feature_names: tuple[str, ...] | None = None,
) -> WelfordFittedModel:
    """Fit Welford channel statistics strictly on records with event_ts <= fit_cutoff_ts."""
    cfg = config or WelfordConfig()
    names = feature_names or cfg.feature_names or DEFAULT_WELFORD_FEATURES
    cutoff_epoch, cutoff_iso = _parse_epoch_utc(fit_cutoff_ts)

    accumulators = {name: RunningWelfordAccumulator(name=name, eps=cfg.eps) for name in names}
    total_seen = 0
    kept_historical = 0
    skipped_future = 0

    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        total_seen += 1
        raw_ts = rec.get("event_ts")
        if raw_ts is None:
            continue
        try:
            evt_epoch, _ = _parse_epoch_utc(raw_ts)
        except ValueError:
            continue
        if evt_epoch > cutoff_epoch:
            skipped_future += 1
            continue
        kept_historical += 1
        for name in names:
            val = _extract_finite_float(rec.get(name))
            if val is not None:
                accumulators[name].update(val)

    channels = {name: acc.finalize() for name, acc in accumulators.items()}
    return WelfordFittedModel(
        fit_cutoff_epoch=cutoff_epoch,
        fit_cutoff_iso=cutoff_iso,
        config_hash=config_hash,
        total_records_seen=total_seen,
        kept_historical_records=kept_historical,
        skipped_future_records=skipped_future,
        eps=cfg.eps,
        channels=channels,
    )


def standardize_features(
    model: WelfordFittedModel,
    raw_features: Mapping[str, Any],
    clip_z: float = 8.0,
) -> StandardizedHeadwayResult:
    """Standardize feature values with zero-variance protection and z-score clipping."""
    normalized: dict[str, float] = {}
    zero_var: list[str] = []
    missing: list[str] = []
    clipped: list[str] = []
    bound = max(1.0, float(clip_z))

    for name, state in model.channels.items():
        val = _extract_finite_float(raw_features.get(name))
        if val is None:
            normalized[name] = 0.0
            missing.append(name)
            if state.zero_variance_flag:
                zero_var.append(name)
            continue

        if state.zero_variance_flag or state.std <= model.eps:
            normalized[name] = 0.0
            zero_var.append(name)
            continue

        denom = math.sqrt(max(state.variance, 0.0) + model.eps)
        z = (val - state.mean) / denom
        if z > bound:
            z = bound
            clipped.append(name)
        elif z < -bound:
            z = -bound
            clipped.append(name)
        normalized[name] = z

    return StandardizedHeadwayResult(
        normalized_values=normalized,
        zero_var_channels=tuple(sorted(set(zero_var))),
        missing_channels=tuple(sorted(set(missing))),
        clipped_channels=tuple(sorted(set(clipped))),
        fit_cutoff_iso=model.fit_cutoff_iso,
        kept_historical_records=model.kept_historical_records,
    )
