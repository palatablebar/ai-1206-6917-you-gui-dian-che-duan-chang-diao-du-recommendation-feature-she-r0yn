"""Contracts for feature PSI drift monitoring and empty/zero-positive safe evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class DriftProbeConfig:
    """Thresholds and binning settings for offline PSI drift and outage evaluation."""

    num_bins: int = 10
    psi_warn_threshold: float = 0.15
    psi_alert_threshold: float = 0.25
    outage_alert_rate: float = 0.30
    eps: float = 1e-6

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "DriftProbeConfig":
        """Create DriftProbeConfig from policy dictionary."""
        if not raw:
            return cls()
        return cls(
            num_bins=max(2, int(raw.get("num_bins", 10))),
            psi_warn_threshold=float(raw.get("psi_warn_threshold", 0.15)),
            psi_alert_threshold=float(raw.get("psi_alert_threshold", 0.25)),
            outage_alert_rate=float(raw.get("outage_alert_rate", 0.30)),
            eps=max(1e-12, float(raw.get("eps", 1e-6))),
        )


@dataclass(frozen=True)
class FeaturePsiReport:
    """PSI distribution comparison report for one continuous feature."""

    feature_name: str
    psi: float
    bin_counts_expected: tuple[int, ...]
    bin_counts_actual: tuple[int, ...]
    empty_bin_count: int
    status: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize single-feature PSI report."""
        return {
            "feature_name": self.feature_name,
            "psi": self.psi,
            "bin_counts_expected": list(self.bin_counts_expected),
            "bin_counts_actual": list(self.bin_counts_actual),
            "empty_bin_count": self.empty_bin_count,
            "status": self.status,
        }


@dataclass(frozen=True)
class RankingSafetySummary:
    """Offline ranking/classification summary safe against zero-positive or empty slices."""

    total_samples: int
    positive_count: int
    negative_count: int
    positive_rate: float
    pr_auc_proxy: float
    brier_score: float
    status: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize ranking summary."""
        return {
            "total_samples": self.total_samples,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "positive_rate": self.positive_rate,
            "pr_auc_proxy": self.pr_auc_proxy,
            "brier_score": self.brier_score,
            "status": self.status,
        }


@dataclass(frozen=True)
class OfflineProbeReport:
    """Aggregate offline drift, outage fallback rate, and safe label evaluation report."""

    total_samples: int
    outage_count: int
    outage_rate: float
    ood_count: int
    ood_rate: float
    mean_psi: float
    max_psi: float
    feature_reports: tuple[FeaturePsiReport, ...]
    label_summary: RankingSafetySummary
    alerts: tuple[str, ...]
    safe_degraded: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize offline evaluation report."""
        return {
            "total_samples": self.total_samples,
            "outage_count": self.outage_count,
            "outage_rate": self.outage_rate,
            "ood_count": self.ood_count,
            "ood_rate": self.ood_rate,
            "mean_psi": self.mean_psi,
            "max_psi": self.max_psi,
            "feature_reports": [r.to_dict() for r in self.feature_reports],
            "label_summary": self.label_summary.to_dict(),
            "alerts": list(self.alerts),
            "safe_degraded": self.safe_degraded,
        }
