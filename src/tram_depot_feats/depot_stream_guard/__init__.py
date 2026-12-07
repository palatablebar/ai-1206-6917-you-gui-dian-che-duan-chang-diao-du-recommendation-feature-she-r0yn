"""Public interface for tram depot turnaround stream guard."""

from tram_depot_feats.depot_stream_guard.contracts import (
    DEFAULT_FUTURE_FIELDS,
    DEFAULT_NULL_SENTINELS,
    GuardedStreamSnapshot,
    RawTurnaroundEvent,
    StreamGuardConfig,
    TramIdentifierError,
)
from tram_depot_feats.depot_stream_guard.service import (
    coerce_optional_float,
    guard_turnaround_stream,
    is_null_sentinel,
    normalize_tram_id,
    parse_utc_epoch,
)

__all__ = [
    "DEFAULT_FUTURE_FIELDS",
    "DEFAULT_NULL_SENTINELS",
    "GuardedStreamSnapshot",
    "RawTurnaroundEvent",
    "StreamGuardConfig",
    "TramIdentifierError",
    "coerce_optional_float",
    "guard_turnaround_stream",
    "is_null_sentinel",
    "normalize_tram_id",
    "parse_utc_epoch",
]
