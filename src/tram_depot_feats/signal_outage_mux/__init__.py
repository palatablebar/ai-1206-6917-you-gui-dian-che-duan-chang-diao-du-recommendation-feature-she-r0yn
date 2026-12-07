"""Public interface for 3-tier signal outage multiplexer and sensor OOD gate."""

from tram_depot_feats.signal_outage_mux.contracts import (
    MuxPolicyConfig,
    MuxResolutionResult,
    OutageTier,
    SignalTelemetryReading,
)
from tram_depot_feats.signal_outage_mux.service import (
    SignalOutageMultiplexer,
    assess_sensor_ood,
)

__all__ = [
    "MuxPolicyConfig",
    "MuxResolutionResult",
    "OutageTier",
    "SignalOutageMultiplexer",
    "SignalTelemetryReading",
    "assess_sensor_ood",
]
