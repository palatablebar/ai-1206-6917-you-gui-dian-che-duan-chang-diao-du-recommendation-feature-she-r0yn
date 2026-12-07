"""Public interface for single-pass Welford headway and turnaround statistics."""

from tram_depot_feats.headway_welford_stat.contracts import (
    StandardizedHeadwayResult,
    WelfordChannelState,
    WelfordConfig,
    WelfordFittedModel,
)
from tram_depot_feats.headway_welford_stat.service import (
    RunningWelfordAccumulator,
    fit_historical_window,
    merge_welford_states,
    standardize_features,
)

__all__ = [
    "RunningWelfordAccumulator",
    "StandardizedHeadwayResult",
    "WelfordChannelState",
    "WelfordConfig",
    "WelfordFittedModel",
    "fit_historical_window",
    "merge_welford_states",
    "standardize_features",
]
