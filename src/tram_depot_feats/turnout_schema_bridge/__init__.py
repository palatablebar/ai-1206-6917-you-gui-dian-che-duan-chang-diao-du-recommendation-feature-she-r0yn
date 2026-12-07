"""Public interface for interlocking schema version bridging."""

from tram_depot_feats.turnout_schema_bridge.contracts import (
    CanonicalInterlockingFeatures,
    InterlockingPayload,
    SchemaCacheMismatchError,
    SchemaPolicyConfig,
    UnsupportedSchemaVersionError,
)
from tram_depot_feats.turnout_schema_bridge.service import (
    TurnoutSchemaBridge,
    compute_speed_bin,
    map_aspect_severity,
    map_turnout_position,
)

__all__ = [
    "CanonicalInterlockingFeatures",
    "InterlockingPayload",
    "SchemaCacheMismatchError",
    "SchemaPolicyConfig",
    "TurnoutSchemaBridge",
    "UnsupportedSchemaVersionError",
    "compute_speed_bin",
    "map_aspect_severity",
    "map_turnout_position",
]
