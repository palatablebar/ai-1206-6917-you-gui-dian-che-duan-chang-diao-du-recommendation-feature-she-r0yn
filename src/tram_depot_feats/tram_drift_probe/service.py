"""Offline PSI drift calculation, outage telemetry audit, and zero-positive safe metrics."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from tram_depot_feats.tram_drift_probe.contracts import (
    DriftProbeConfig,
    FeaturePsiReport,
    OfflineProbeReport,
    RankingSafetySummary,
)


def _clean_numeric_series(values: Sequence[Any]) -> list[float]:
    cleaned: list[float] = []
    for raw in values:
        if raw is None or isinstance(raw, bool):
            continue
        try:
            num = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num) and num not in (-999.0, -9999.0):
            cleaned.append(num)
    return cleaned


def _quantile_edges(sorted_vals: list[float], num_bins: int) -> list[float]:
    n = len(sorted_vals)
    if n <= 1:
        return []
    edges: list[float] = []
    for idx in range(1, num_bins):
        pos = idx * (n - 1) / num_bins
        lo = int(math.floor(pos))
        hi = min(n - 1, lo + 1)
        frac = pos - lo
        val = sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
        if not edges or val > edges[-1] + 1e-12:
            edges.append(val)
    return edges


def _bucket_counts(values: list[float], interior_edges: list[float]) -> list[int]:
    counts = [0] * (len(interior_edges) + 1)
    for val in values:
        placed = False
        for idx, edge in enumerate(interior_edges):
            if val <= edge:
                counts[idx] += 1
                placed = True
                break
        if not placed:
            counts[-1] += 1
    return counts


def compute_psi(
    feature_name: str,
    expected_values: Sequence[Any],
    actual_values: Sequence[Any],
    config: DriftProbeConfig | None = None,
) -> FeaturePsiReport:
    """Compute Population Stability Index safely even with empty slices or zero-count bins."""
    cfg = config or DriftProbeConfig()
    exp_clean = _clean_numeric_series(expected_values)
    act_clean = _clean_numeric_series(actual_values)

    if not exp_clean or not act_clean:
        return FeaturePsiReport(
            feature_name=feature_name,
            psi=0.0,
            bin_counts_expected=(),
            bin_counts_actual=(),
            empty_bin_count=cfg.num_bins,
            status="INSUFFICIENT_DATA",
        )

    exp_sorted = sorted(exp_clean)
    edges = _quantile_edges(exp_sorted, cfg.num_bins)
    exp_counts = _bucket_counts(exp_clean, edges)
    act_counts = _bucket_counts(act_clean, edges)

    exp_total = float(len(exp_clean))
    act_total = float(len(act_clean))
    psi_total = 0.0
    empty_bins = 0

    for c_exp, c_act in zip(exp_counts, act_counts):
        if c_exp == 0 or c_act == 0:
            empty_bins += 1
        p_exp = max(cfg.eps, c_exp / exp_total)
        p_act = max(cfg.eps, c_act / act_total)
        psi_total += (p_act - p_exp) * math.log(p_act / p_exp)

    if not math.isfinite(psi_total) or psi_total < 0.0:
        psi_total = 0.0

    if psi_total >= cfg.psi_alert_threshold:
        status = "ALERT"
    elif psi_total >= cfg.psi_warn_threshold:
        status = "WARN"
    else:
        status = "OK"

    return FeaturePsiReport(
        feature_name=feature_name,
        psi=psi_total,
        bin_counts_expected=tuple(exp_counts),
        bin_counts_actual=tuple(act_counts),
        empty_bin_count=empty_bins,
        status=status,
    )


def compute_precision_recall_summary(
    y_true: Sequence[Any],
    y_score: Sequence[Any],
) -> RankingSafetySummary:
    """Compute Brier score and average-precision proxy without crashing on zero-positive labels."""
    pairs: list[tuple[int, float]] = []
    for yt, ys in zip(y_true, y_score):
        if yt is None or ys is None:
            continue
        try:
            label = 1 if int(yt) > 0 else 0
            score = float(ys)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(score):
            continue
        clipped_score = min(1.0, max(0.0, score))
        pairs.append((label, clipped_score))

    n = len(pairs)
    if n == 0:
        return RankingSafetySummary(
            total_samples=0,
            positive_count=0,
            negative_count=0,
            positive_rate=0.0,
            pr_auc_proxy=0.0,
            brier_score=0.0,
            status="EMPTY_LABELS",
        )

    pos_count = sum(label for label, _ in pairs)
    neg_count = n - pos_count
    brier = sum((score - label) ** 2 for label, score in pairs) / n

    if pos_count == 0:
        return RankingSafetySummary(
            total_samples=n,
            positive_count=0,
            negative_count=neg_count,
            positive_rate=0.0,
            pr_auc_proxy=0.0,
            brier_score=brier,
            status="ZERO_POSITIVES_SAFE",
        )

    if neg_count == 0:
        return RankingSafetySummary(
            total_samples=n,
            positive_count=pos_count,
            negative_count=0,
            positive_rate=1.0,
            pr_auc_proxy=1.0,
            brier_score=brier,
            status="ALL_POSITIVES_SAFE",
        )

    ranked = sorted(pairs, key=lambda item: item[1], reverse=True)
    tp = 0
    precisions_at_hits: list[float] = []
    for rank_idx, (label, _) in enumerate(ranked, start=1):
        if label == 1:
            tp += 1
            precisions_at_hits.append(tp / rank_idx)
    ap = sum(precisions_at_hits) / pos_count if precisions_at_hits else 0.0

    return RankingSafetySummary(
        total_samples=n,
        positive_count=pos_count,
        negative_count=neg_count,
        positive_rate=pos_count / n,
        pr_auc_proxy=ap,
        brier_score=brier,
        status="OK",
    )


def evaluate_depot_drift(
    expected_frames: Sequence[Mapping[str, Any]],
    actual_frames: Sequence[Mapping[str, Any]],
    feature_names: Sequence[str] = ("headway_sec", "dwell_sec", "turnaround_sec"),
    y_true: Sequence[Any] = (),
    y_score: Sequence[Any] = (),
    config: DriftProbeConfig | None = None,
) -> OfflineProbeReport:
    """Evaluate feature PSI drift, signal outage fallback ratio, OOD rate, and label safety."""
    cfg = config or DriftProbeConfig()
    feature_reports: list[FeaturePsiReport] = []
    alerts: list[str] = []

    for fname in feature_names:
        exp_series = [row.get(fname) for row in expected_frames if isinstance(row, Mapping)]
        act_series = [row.get(fname) for row in actual_frames if isinstance(row, Mapping)]
        rep = compute_psi(fname, exp_series, act_series, config=cfg)
        feature_reports.append(rep)
        if rep.status == "ALERT":
            alerts.append(f"psi_alert:{fname}={rep.psi:.4f}")
        elif rep.status == "WARN":
            alerts.append(f"psi_warn:{fname}={rep.psi:.4f}")

    total_actual = len(actual_frames)
    outage_count = 0
    ood_count = 0
    for row in actual_frames:
        if not isinstance(row, Mapping):
            continue
        tier = str(row.get("tier") or row.get("fallback_tier") or "L1_LIVE").upper()
        if tier in {"L2_NEIGHBOR", "L3_BASELINE", "OOD_REJECTED"} or bool(row.get("fallback_used", False)):
            outage_count += 1
        if bool(row.get("ood_rejected", False)) or tier == "OOD_REJECTED":
            ood_count += 1

    outage_rate = (outage_count / total_actual) if total_actual > 0 else 0.0
    ood_rate = (ood_count / total_actual) if total_actual > 0 else 0.0
    if outage_rate > cfg.outage_alert_rate:
        alerts.append(f"outage_rate_high:{outage_rate:.3f}>{cfg.outage_alert_rate:.3f}")

    active_psis = [r.psi for r in feature_reports if r.status != "INSUFFICIENT_DATA"]
    mean_psi = (sum(active_psis) / len(active_psis)) if active_psis else 0.0
    max_psi = max(active_psis) if active_psis else 0.0

    label_summary = compute_precision_recall_summary(y_true, y_score)
    safe_degraded = (
        label_summary.status in {"EMPTY_LABELS", "ZERO_POSITIVES_SAFE", "ALL_POSITIVES_SAFE"}
        or any(r.status == "INSUFFICIENT_DATA" or r.empty_bin_count > 0 for r in feature_reports)
    )
    if label_summary.status in {"EMPTY_LABELS", "ZERO_POSITIVES_SAFE"}:
        alerts.append(f"label_slice_degraded:{label_summary.status}")

    return OfflineProbeReport(
        total_samples=total_actual,
        outage_count=outage_count,
        outage_rate=outage_rate,
        ood_count=ood_count,
        ood_rate=ood_rate,
        mean_psi=mean_psi,
        max_psi=max_psi,
        feature_reports=tuple(feature_reports),
        label_summary=label_summary,
        alerts=tuple(alerts),
        safe_degraded=safe_degraded,
    )
