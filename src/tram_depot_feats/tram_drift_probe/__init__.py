"""Public interface for offline PSI drift and outage evaluation probe."""

from tram_depot_feats.tram_drift_probe.contracts import (
    DriftProbeConfig,
    FeaturePsiReport,
    OfflineProbeReport,
    RankingSafetySummary,
)
from tram_depot_feats.tram_drift_probe.service import (
    compute_precision_recall_summary,
    compute_psi,
    evaluate_depot_drift,
)

__all__ = [
    "DriftProbeConfig",
    "FeaturePsiReport",
    "OfflineProbeReport",
    "RankingSafetySummary",
    "compute_precision_recall_summary",
    "compute_psi",
    "evaluate_depot_drift",
]
