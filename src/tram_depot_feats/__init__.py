"""Tram depot dispatch feature assembly, contract versioning, and signal outage fallback."""

from tram_depot_feats.feature_hub import TramFeatureHub
from tram_depot_feats.wal_store import TramWalStore

__version__ = "0.1.0"

__all__ = [
    "TramFeatureHub",
    "TramWalStore",
    "__version__",
]
