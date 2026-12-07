"""Temporal stream guard preventing future leakage and sentinel corruption."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import re
from typing import Any, Iterable, Mapping
import unicodedata

from tram_depot_feats.depot_stream_guard.contracts import (
    DEFAULT_NULL_SENTINELS,
    GuardedStreamSnapshot,
    RawTurnaroundEvent,
    StreamGuardConfig,
    TramIdentifierError,
)


_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\ufeff\u2060]")
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_tram_id(raw_id: Any) -> str:
    """Normalize tram identifier via NFKC while strictly preserving leading zeros."""
    if raw_id is None:
        raise TramIdentifierError("tram_id cannot be None")
    if isinstance(raw_id, bool):
        raise TramIdentifierError("tram_id cannot be boolean")
    if isinstance(raw_id, int):
        text = str(raw_id)
    elif isinstance(raw_id, float):
        if not math.isfinite(raw_id) or not raw_id.is_integer():
            raise TramIdentifierError(f"invalid float tram_id: {raw_id!r}")
        text = str(int(raw_id))
    else:
        text = str(raw_id)

    text = unicodedata.normalize("NFKC", text)
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _WHITESPACE_RE.sub("", text).upper()
    if not text or text in {"N/A", "NA", "NULL", "NONE", "--", "-"}:
        raise TramIdentifierError(f"empty or sentinel tram_id: {raw_id!r}")
    return text


def parse_utc_epoch(value: Any) -> tuple[float, str]:
    """Parse an ISO-8601 string or epoch float into (utc_epoch, iso_z)."""
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError(f"non-finite timestamp: {value!r}")
        epoch = float(value)
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        return epoch, dt.isoformat().replace("+00:00", "Z")

    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    epoch = dt.timestamp()
    return epoch, dt.isoformat().replace("+00:00", "Z")


def is_null_sentinel(
    value: Any,
    sentinels: tuple[Any, ...] = DEFAULT_NULL_SENTINELS,
) -> bool:
    """Return True if value represents a missing or sentinel placeholder."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        fval = float(value)
        if not math.isfinite(fval):
            return True
        for s in sentinels:
            if isinstance(s, (int, float)) and not isinstance(s, bool) and fval == float(s):
                return True
        return False
    text = unicodedata.normalize("NFKC", str(value))
    text = _ZERO_WIDTH_RE.sub("", text).strip()
    if not text:
        return True
    lowered = text.lower()
    for s in sentinels:
        if isinstance(s, str) and lowered == s.strip().lower():
            return True
    try:
        parsed = float(text)
    except ValueError:
        return False
    if not math.isfinite(parsed):
        return True
    for s in sentinels:
        if isinstance(s, (int, float)) and not isinstance(s, bool) and parsed == float(s):
            return True
    return False


def coerce_optional_float(
    value: Any,
    sentinels: tuple[Any, ...] = DEFAULT_NULL_SENTINELS,
    min_bound: float | None = None,
    max_bound: float | None = None,
) -> tuple[float | None, bool]:
    """Convert raw numeric field to float or None; returns (value, was_sanitized)."""
    if is_null_sentinel(value, sentinels):
        return None, True
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None, True
    if not math.isfinite(numeric):
        return None, True
    if min_bound is not None and numeric < min_bound:
        return None, True
    if max_bound is not None and numeric > max_bound:
        return None, True
    return numeric, False


def _extract_track_label(raw_track: Any, fallback: str) -> str:
    text = unicodedata.normalize("NFKC", str(raw_track or "")).strip().upper()
    text = _ZERO_WIDTH_RE.sub("", text)
    if not text or text in {"N/A", "NULL", "NONE", "--"}:
        return fallback
    return text


def guard_turnaround_stream(
    tram_id: Any,
    decision_ts: Any,
    events: Iterable[Mapping[str, Any]],
    depot_track: str = "T-01",
    config: StreamGuardConfig | None = None,
) -> GuardedStreamSnapshot:
    """Filter turnaround events strictly to event_ts <= decision_ts and strip future labels."""
    cfg = config or StreamGuardConfig()
    norm_tram = normalize_tram_id(tram_id)
    norm_track = _extract_track_label(depot_track, "T-01")
    dec_epoch, dec_iso = parse_utc_epoch(decision_ts)
    lookback_floor = dec_epoch - max(0.0, cfg.max_lookback_sec)

    kept: list[RawTurnaroundEvent] = []
    dropped_future = 0
    dropped_stale = 0
    sanitized_nulls = 0
    stripped_labels: set[str] = set()
    warnings: list[str] = []

    for raw_evt in events:
        if not isinstance(raw_evt, Mapping):
            sanitized_nulls += 1
            continue
        for field_name in cfg.strip_future_fields:
            if field_name in raw_evt:
                stripped_labels.add(field_name)

        raw_ts = raw_evt.get("event_ts")
        if raw_ts is None:
            sanitized_nulls += 1
            warnings.append("event_missing_timestamp")
            continue
        try:
            evt_epoch, evt_iso = parse_utc_epoch(raw_ts)
        except ValueError:
            sanitized_nulls += 1
            warnings.append("event_unparseable_timestamp")
            continue

        if evt_epoch > dec_epoch:
            dropped_future += 1
            continue
        if evt_epoch < lookback_floor:
            dropped_stale += 1
            continue

        headway, hw_dirty = coerce_optional_float(
            raw_evt.get("headway_sec"),
            cfg.null_sentinels,
            cfg.min_headway_sec,
            cfg.max_headway_sec,
        )
        dwell, dw_dirty = coerce_optional_float(
            raw_evt.get("dwell_sec"),
            cfg.null_sentinels,
            cfg.min_dwell_sec,
            cfg.max_dwell_sec,
        )
        turnaround, ta_dirty = coerce_optional_float(
            raw_evt.get("turnaround_sec"),
            cfg.null_sentinels,
            0.0,
            cfg.max_headway_sec,
        )
        sanitized_nulls += int(hw_dirty) + int(dw_dirty) + int(ta_dirty)

        clean_meta = {
            str(k): v
            for k, v in raw_evt.items()
            if k not in cfg.strip_future_fields
            and k not in {"event_ts", "headway_sec", "dwell_sec", "turnaround_sec"}
        }
        evt_track = _extract_track_label(raw_evt.get("depot_track"), norm_track)
        evt_kind = str(raw_evt.get("event_kind") or "turnaround").strip().lower()
        turnout_state = str(raw_evt.get("turnout_state") or "UNKNOWN").strip().upper()
        kept.append(
            RawTurnaroundEvent(
                tram_id=norm_tram,
                depot_track=evt_track,
                event_ts_epoch=evt_epoch,
                event_ts_iso=evt_iso,
                event_kind=evt_kind,
                headway_sec=headway,
                dwell_sec=dwell,
                turnaround_sec=turnaround,
                turnout_state=turnout_state,
                metadata=clean_meta,
            )
        )

    kept.sort(key=lambda item: item.event_ts_epoch)

    if dropped_future > 0:
        warnings.append(f"dropped_{dropped_future}_future_events")
    if stripped_labels:
        warnings.append(f"stripped_{len(stripped_labels)}_future_label_fields")

    valid_headways = [e.headway_sec for e in kept if e.headway_sec is not None]
    valid_dwells = [e.dwell_sec for e in kept if e.dwell_sec is not None]
    valid_turnarounds = [e.turnaround_sec for e in kept if e.turnaround_sec is not None]

    latest_headway = valid_headways[-1] if valid_headways else None
    mean_dwell = sum(valid_dwells) / len(valid_dwells) if valid_dwells else None
    mean_turnaround = (
        sum(valid_turnarounds) / len(valid_turnarounds) if valid_turnarounds else None
    )
    last_age = (dec_epoch - kept[-1].event_ts_epoch) if kept else None

    return GuardedStreamSnapshot(
        tram_id=norm_tram,
        depot_track=norm_track,
        decision_ts_epoch=dec_epoch,
        decision_ts_iso=dec_iso,
        kept_events=tuple(kept),
        dropped_future_count=dropped_future,
        dropped_stale_count=dropped_stale,
        stripped_label_fields=tuple(sorted(stripped_labels)),
        sanitized_null_count=sanitized_nulls,
        latest_headway_sec=latest_headway,
        mean_dwell_sec=mean_dwell,
        mean_turnaround_sec=mean_turnaround,
        turnaround_count=len(kept),
        last_event_age_sec=last_age,
        warnings=tuple(sorted(set(warnings))),
    )
