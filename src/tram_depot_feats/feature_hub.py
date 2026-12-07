"""End-to-end orchestrator wiring all 8 tram depot feature subsystems."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from tram_depot_feats.depot_feat_audit import DepotFeatureAuditLedger
from tram_depot_feats.depot_stream_guard import (
    StreamGuardConfig,
    guard_turnaround_stream,
)
from tram_depot_feats.headway_welford_stat import (
    WelfordConfig,
    WelfordFittedModel,
    fit_historical_window,
    standardize_features,
)
from tram_depot_feats.signal_outage_mux import (
    MuxPolicyConfig,
    SignalOutageMultiplexer,
)
from tram_depot_feats.tram_batch_packer import (
    TramSequenceItem,
    masked_pool_and_project,
    pack_masked_batch,
    verify_single_vs_batch_parity,
)
from tram_depot_feats.tram_contract_vault import (
    CyclicContractDagError,
    StaleContractVersionError,
    TramContractVault,
)
from tram_depot_feats.tram_drift_probe import (
    DriftProbeConfig,
    evaluate_depot_drift,
)
from tram_depot_feats.turnout_schema_bridge import (
    SchemaPolicyConfig,
    TurnoutSchemaBridge,
)
from tram_depot_feats.wal_store import TramWalStore


def _default_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json_if_exists(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


class TramFeatureHub:
    """High-level feature assembly, contract management, and diagnostics hub."""

    def __init__(
        self,
        db_path: str | Path = "/tmp/tram_depot_feats.sqlite3",
        policy_path: str | Path | None = None,
        baseline_path: str | Path | None = None,
    ) -> None:
        root = _default_root()
        resolved_policy = Path(policy_path) if policy_path else (root / "configs" / "tram_feature_policy.json")
        resolved_baseline = Path(baseline_path) if baseline_path else (root / "configs" / "depot_baseline_stats.json")

        self.policy_data = _load_json_if_exists(resolved_policy)
        self.baseline_data = _load_json_if_exists(resolved_baseline)
        self.root_dir = root

        self.stream_cfg = StreamGuardConfig.from_mapping(self.policy_data.get("stream_guard"))
        self.schema_cfg = SchemaPolicyConfig.from_mapping(self.policy_data.get("turnout_schema"))
        self.welford_cfg = WelfordConfig.from_mapping(self.policy_data.get("welford"))
        self.mux_cfg = MuxPolicyConfig.from_mapping(self.policy_data.get("signal_mux"))
        self.drift_cfg = DriftProbeConfig.from_mapping(self.policy_data.get("drift_probe"))

        batch_cfg = self.policy_data.get("batch_packer") or {}
        self.pad_sentinel = float(batch_cfg.get("pad_sentinel", -9999.0))
        self.parity_tolerance = float(batch_cfg.get("parity_tolerance", 1e-6))
        self.projection_weights = tuple(
            float(w) for w in batch_cfg.get("projection_weights", [0.42, -0.31, 0.27, 0.18, -0.22, 0.15])
        )

        self.wal_store = TramWalStore(db_path=db_path)
        self.schema_bridge = TurnoutSchemaBridge(policy=self.schema_cfg)
        self.outage_mux = SignalOutageMultiplexer(
            policy=self.mux_cfg,
            depot_baselines=self.baseline_data.get("depot_baselines"),
            neighbor_topology=self.baseline_data.get("neighbor_topology"),
            cache_store=self.wal_store,
        )
        self.audit_ledger = DepotFeatureAuditLedger()
        existing_entries = self.wal_store.load_audit_entries()
        if existing_entries:
            self.audit_ledger.load_entries(existing_entries)

        self.contract_vault = TramContractVault(
            db_path=db_path,
            schema_bridge=self.schema_bridge,
            outage_mux=self.outage_mux,
            audit_ledger=self.audit_ledger,
        )
        dag_edges = self.policy_data.get("contract_dag_edges") or {
            "depot_stream_guard": [],
            "turnout_schema_bridge": ["depot_stream_guard"],
            "headway_welford_stat": ["depot_stream_guard"],
            "signal_outage_mux": ["turnout_schema_bridge"],
            "tram_batch_packer": ["headway_welford_stat", "signal_outage_mux"],
            "depot_feat_audit": ["tram_batch_packer"],
        }
        active_contract = self.contract_vault.bootstrap_if_empty(
            schema_family=str(self.policy_data.get("active_schema_version", "v3")),
            payload=self.policy_data or {"active_schema_version": "v3"},
            dag_edges=dag_edges,
        )
        self._active_contract = active_contract
        self.welford_model = self._fit_default_welford()

    def _fit_default_welford(self) -> WelfordFittedModel:
        records = self.baseline_data.get("historical_records") or [
            {
                "event_ts": "2026-12-05T04:10:00Z",
                "headway_sec": 300.0,
                "dwell_sec": 45.0,
                "turnaround_sec": 240.0,
                "speed_limit_kph": 35.0,
            },
            {
                "event_ts": "2026-12-05T04:20:00Z",
                "headway_sec": 340.0,
                "dwell_sec": 51.0,
                "turnaround_sec": 270.0,
                "speed_limit_kph": 40.0,
            },
        ]
        cutoff = self.baseline_data.get("fit_cutoff_ts", "2026-12-05T06:00:00Z")
        model = fit_historical_window(
            records=records,
            fit_cutoff_ts=cutoff,
            config=self.welford_cfg,
            config_hash=self.contract_vault.get_active_contract().config_hash,
        )
        self.wal_store.save_welford_snapshot(
            snapshot_id="default_baseline",
            fit_cutoff_iso=model.fit_cutoff_iso,
            config_hash=model.config_hash,
            model_dict=model.to_dict(),
        )
        return model

    def fit_welford_from_records(
        self,
        records: Sequence[Mapping[str, Any]],
        fit_cutoff_ts: Any,
    ) -> WelfordFittedModel:
        """Fit Welford statistics strictly up to fit_cutoff_ts and update active scaler."""
        active = self.contract_vault.get_active_contract()
        model = fit_historical_window(
            records=records,
            fit_cutoff_ts=fit_cutoff_ts,
            config=self.welford_cfg,
            config_hash=active.config_hash,
        )
        self.welford_model = model
        self.wal_store.save_welford_snapshot(
            snapshot_id=f"fit_{active.version}",
            fit_cutoff_iso=model.fit_cutoff_iso,
            config_hash=model.config_hash,
            model_dict=model.to_dict(),
        )
        return model

    def _assemble_single_internal(
        self,
        request: Mapping[str, Any],
        record_audit: bool = True,
    ) -> tuple[dict[str, Any], TramSequenceItem]:
        active = self.contract_vault.get_active_contract()
        decision_ts = request.get("decision_ts", "2026-12-06T07:30:00Z")
        depot_track = str(request.get("depot_track") or request.get("track_id") or "T-01")
        stream_snap = guard_turnaround_stream(
            tram_id=request.get("tram_id", "0001"),
            decision_ts=decision_ts,
            events=request.get("events", ()),
            depot_track=depot_track,
            config=self.stream_cfg,
        )

        interlocking_raw = dict(
            request.get("interlocking")
            or {
                "schema_version": "v3",
                "track_id": stream_snap.depot_track,
                "turnout_position": "NORMAL",
                "occupancy_code": 0,
                "aspect_signal": "PROCEED",
                "route_locked": True,
                "speed_limit_kph": 35.0,
            }
        )
        interlocking_raw.setdefault("track_id", stream_snap.depot_track)
        strict_hash = bool(request.get("strict_config_hash", True))
        canonical_interlocking = self.schema_bridge.bridge_to_canonical(
            interlocking_raw, strict_hash=strict_hash
        )

        telemetry_raw = dict(
            request.get("telemetry")
            or {
                "track_id": stream_snap.depot_track,
                "observed_ts": decision_ts,
                "stream_alive": True,
                "headway_sec": stream_snap.latest_headway_sec or 320.0,
                "dwell_sec": stream_snap.mean_dwell_sec or 46.0,
                "turnout_temp_c": 22.5,
                "axle_voltage_v": 24.0,
                "track_circuit_ma": 315.0,
            }
        )
        telemetry_raw.setdefault("track_id", stream_snap.depot_track)
        mux_result = self.outage_mux.resolve_signal(
            raw_reading=telemetry_raw,
            decision_ts=decision_ts,
            reject_ood_strictly=bool(request.get("reject_ood_strictly", True)),
        )

        raw_for_welford = {
            "headway_sec": (
                stream_snap.latest_headway_sec
                if stream_snap.latest_headway_sec is not None
                else mux_result.resolved_features.get("headway_sec")
            ),
            "dwell_sec": (
                stream_snap.mean_dwell_sec
                if stream_snap.mean_dwell_sec is not None
                else mux_result.resolved_features.get("dwell_sec")
            ),
            "turnaround_sec": stream_snap.mean_turnaround_sec,
            "speed_limit_kph": canonical_interlocking.speed_kph_aligned,
        }
        welford_res = standardize_features(
            self.welford_model,
            raw_for_welford,
            clip_z=self.welford_cfg.clip_z,
        )

        # Construct variable-length causal step sequence for batch packing
        step_vectors: list[tuple[float, ...]] = []
        base_tail = (
            canonical_interlocking.aspect_severity,
            canonical_interlocking.lock_integrity,
        )
        for evt in stream_snap.kept_events:
            evt_norm = standardize_features(
                self.welford_model,
                {
                    "headway_sec": evt.headway_sec,
                    "dwell_sec": evt.dwell_sec,
                    "turnaround_sec": evt.turnaround_sec,
                    "speed_limit_kph": canonical_interlocking.speed_kph_aligned,
                },
                clip_z=self.welford_cfg.clip_z,
            )
            step_vectors.append(
                evt_norm.ordered_vector(self.welford_cfg.feature_names) + base_tail
            )
        if not step_vectors:
            step_vectors.append(
                welford_res.ordered_vector(self.welford_cfg.feature_names) + base_tail
            )

        seq_item = TramSequenceItem.from_vectors(
            tram_id=stream_snap.tram_id,
            vectors=step_vectors,
            feature_names=self.welford_cfg.feature_names + ("aspect_severity", "lock_integrity"),
        )
        single_batch = pack_masked_batch([seq_item], pad_sentinel=self.pad_sentinel)
        single_proj = masked_pool_and_project(single_batch, weights=self.projection_weights)[0]

        if record_audit:
            entry = self.audit_ledger.record_frame(
                tram_id=stream_snap.tram_id,
                decision_ts=stream_snap.decision_ts_iso,
                contract_version=active.version,
                config_hash=active.config_hash,
                fallback_tier=mux_result.tier.value,
                ood_rejected=mux_result.ood_rejected,
                dropped_future_count=stream_snap.dropped_future_count,
                payload_summary={
                    "depot_track": stream_snap.depot_track,
                    "dispatch_logit": single_proj.dispatch_logit,
                    "source_schema": canonical_interlocking.source_version,
                    "zero_var_channels": list(welford_res.zero_var_channels),
                },
            )
            self.wal_store.append_audit_entry(entry)

        frame_dict = {
            "tram_id": stream_snap.tram_id,
            "contract_version": active.version,
            "config_hash": active.config_hash,
            "stream_guard": stream_snap.to_dict(),
            "interlocking": canonical_interlocking.to_dict(),
            "signal_mux": mux_result.to_dict(),
            "welford": welford_res.to_dict(),
            "projection": single_proj.to_dict(),
        }
        return frame_dict, seq_item

    def assemble_frame(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Assemble one dispatch feature frame and append an audit entry."""
        frame_dict, _ = self._assemble_single_internal(request, record_audit=True)
        return frame_dict

    def assemble_batch(self, requests: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Assemble a dynamically padded batch of dispatch frames with parity verification."""
        frames: list[dict[str, Any]] = []
        seq_items: list[TramSequenceItem] = []
        for req in requests:
            frame_dict, seq_item = self._assemble_single_internal(req, record_audit=True)
            frames.append(frame_dict)
            seq_items.append(seq_item)

        packed = pack_masked_batch(seq_items, pad_sentinel=self.pad_sentinel)
        batch_projections = masked_pool_and_project(packed, weights=self.projection_weights)
        parity = verify_single_vs_batch_parity(
            seq_items,
            weights=self.projection_weights,
            pad_sentinel=self.pad_sentinel,
            tolerance=self.parity_tolerance,
        )
        return {
            "frames": frames,
            "packed_batch": packed.to_dict(),
            "batch_projections": [p.to_dict() for p in batch_projections],
            "parity_report": parity.to_dict(),
        }

    def upgrade_contract(
        self,
        expected_version: int,
        schema_family: str,
        payload: Mapping[str, Any],
        dag_edges: Mapping[str, Sequence[str]],
        actor: str = "dispatcher",
        note: str = "contract upgrade",
    ) -> dict[str, Any]:
        """Upgrade active feature contract and invalidate downstream caches."""
        result = self.contract_vault.upgrade_contract(
            expected_version=expected_version,
            schema_family=schema_family,
            payload=payload,
            dag_edges=dag_edges,
            actor=actor,
            note=note,
        )
        if "turnout_schema" in payload:
            self.schema_bridge.update_policy(
                SchemaPolicyConfig.from_mapping(payload.get("turnout_schema")),
                new_config_hash=result.new_config_hash,
            )
        entry = self.audit_ledger.record_frame(
            tram_id="SYSTEM",
            decision_ts=self.baseline_data.get("fit_cutoff_ts", "2026-12-06T07:30:00Z"),
            contract_version=result.active_version,
            config_hash=result.new_config_hash,
            fallback_tier="CONTRACT_EVENT",
            ood_rejected=False,
            dropped_future_count=0,
            event_type="CONTRACT_UPGRADE",
            payload_summary=result.to_dict(),
        )
        self.wal_store.append_audit_entry(entry)
        return result.to_dict()

    def rollback_contract(
        self,
        target_version: int,
        expected_version: int,
        actor: str = "dispatcher",
        note: str = "contract rollback",
    ) -> dict[str, Any]:
        """Roll back active contract version and invalidate downstream caches."""
        result = self.contract_vault.rollback_contract(
            target_version=target_version,
            expected_version=expected_version,
            actor=actor,
            note=note,
        )
        entry = self.audit_ledger.record_frame(
            tram_id="SYSTEM",
            decision_ts=self.baseline_data.get("fit_cutoff_ts", "2026-12-06T07:30:00Z"),
            contract_version=result.active_version,
            config_hash=result.new_config_hash,
            fallback_tier="CONTRACT_EVENT",
            ood_rejected=False,
            dropped_future_count=0,
            event_type="CONTRACT_ROLLBACK",
            payload_summary=result.to_dict(),
        )
        self.wal_store.append_audit_entry(entry)
        return result.to_dict()

    def evaluate_drift(
        self,
        expected_frames: Sequence[Mapping[str, Any]],
        actual_frames: Sequence[Mapping[str, Any]],
        feature_names: Sequence[str] = ("headway_sec", "dwell_sec", "turnaround_sec"),
        y_true: Sequence[Any] = (),
        y_score: Sequence[Any] = (),
    ) -> dict[str, Any]:
        """Run offline PSI drift, outage rate, and label-safe evaluation."""
        report = evaluate_depot_drift(
            expected_frames=expected_frames,
            actual_frames=actual_frames,
            feature_names=feature_names,
            y_true=y_true,
            y_score=y_score,
            config=self.drift_cfg,
        )
        return report.to_dict()

    def export_audit(self, output_path: str | Path) -> dict[str, Any]:
        """Export audit ledger atomically via os.replace."""
        receipt = self.audit_ledger.export_snapshot_atomic(output_path)
        return receipt.to_dict()

    def run_demo(self, export_path: str | Path = "/tmp/tram_depot_audit_snapshot.json") -> dict[str, Any]:
        """Run clean multi-version turnaround feature assembly, batching, upgrade, and export."""
        contracts_sample = _load_json_if_exists(self.root_dir / "sample_data" / "interlocking_contracts_v1_v3.json")
        payloads = contracts_sample.get("payloads") or [
            {"schema_version": "v1", "track_id": "T-01", "turnout_position": 0, "occupancy_code": 0, "aspect_signal": "G", "route_locked": True, "speed_limit_kph": 35.0},
            {"schema_version": "v2", "track_id": "T-02", "turnout_position": "REVERSE", "occupancy_code": 0, "aspect_signal": "SHUNT", "route_locked": True, "speed_band": "LOW_25"},
            {"schema_version": "v3", "track_id": "T-03", "turnout_position": "NORMAL", "occupancy_code": 0, "aspect_signal": "PROCEED", "route_locked": True, "speed_limit_kph": 45.0, "shunt_mode": False, "axle_counter_delta": 0},
        ]
        requests = [
            {
                "tram_id": f"000{idx + 1}",
                "depot_track": p.get("track_id", f"T-0{idx + 1}"),
                "decision_ts": "2026-12-06T07:30:00Z",
                "events": [
                    {
                        "event_ts": "2026-12-06T07:12:00Z",
                        "headway_sec": 310.0 + idx * 10.0,
                        "dwell_sec": 44.0 + idx * 2.0,
                        "turnaround_sec": 245.0 + idx * 5.0,
                    }
                    for _ in range(idx + 1)
                ],
                "interlocking": p,
                "telemetry": {
                    "track_id": p.get("track_id", f"T-0{idx + 1}"),
                    "observed_ts": "2026-12-06T07:29:45Z",
                    "stream_alive": True,
                    "headway_sec": 315.0 + idx * 8.0,
                    "dwell_sec": 46.0 + idx * 1.5,
                    "turnout_temp_c": 22.5,
                    "axle_voltage_v": 24.0,
                    "track_circuit_ma": 315.0,
                },
            }
            for idx, p in enumerate(payloads)
        ]
        batch_result = self.assemble_batch(requests)
        active = self.contract_vault.get_active_contract()
        upgrade_res = self.upgrade_contract(
            expected_version=active.version,
            schema_family="v3",
            payload=dict(active.payload, release_tag="demo-rev-2"),
            dag_edges=active.dag_edges,
            actor="demo_runner",
            note="demo contract revision",
        )
        export_receipt = self.export_audit(export_path)
        return {
            "mode": "demo",
            "active_contract_after": self.contract_vault.get_active_contract().to_dict(),
            "batch_parity": batch_result["parity_report"],
            "frame_count": len(batch_result["frames"]),
            "upgrade_result": upgrade_res,
            "audit_export": export_receipt,
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        """Run dirty streams, zero-variance stats, outage fallback, OOD rejection, and conflict tests."""
        stream_sample = _load_json_if_exists(self.root_dir / "sample_data" / "depot_turnaround_stream_dirty.json")
        outage_sample = _load_json_if_exists(self.root_dir / "sample_data" / "signal_outage_drift_eval.json")
        contracts_sample = _load_json_if_exists(self.root_dir / "sample_data" / "interlocking_contracts_v1_v3.json")

        # Seed T-01 neighbor cache so T-02 outage hits L2_NEIGHBOR, while T-04 hits L3_BASELINE
        self.outage_mux.seed_neighbor_cache(
            "T-01",
            "2026-12-06T07:28:00Z",
            {
                "headway_sec": 316.0,
                "dwell_sec": 45.0,
                "turnout_temp_c": 22.2,
                "axle_voltage_v": 24.0,
                "track_circuit_ma": 318.0,
            },
        )

        streams = stream_sample.get("streams") or [
            {
                "tram_id": "００４２\u200b",
                "depot_track": "T-01",
                "events": [
                    {
                        "event_ts": "2026-12-06T07:25:00Z",
                        "headway_sec": -999,
                        "dwell_sec": "N/A",
                        "turnaround_sec": 250.0,
                        "future_on_time_rate": 0.99,
                    },
                    {
                        "event_ts": "2026-12-06T07:35:00Z",
                        "headway_sec": 300.0,
                        "dwell_sec": 40.0,
                        "turnaround_sec": 235.0,
                        "realized_punctuality_label": 1,
                    },
                ],
            }
        ]
        decision_ts = stream_sample.get("decision_ts", "2026-12-06T07:30:00Z")
        dirty_stream_res = self.assemble_frame(
            {
                "tram_id": streams[0]["tram_id"],
                "depot_track": streams[0].get("depot_track", "T-01"),
                "decision_ts": decision_ts,
                "events": streams[0]["events"],
            }
        )

        # Outage & OOD cases
        telemetry_cases = outage_sample.get("telemetry_cases") or []
        mux_outcomes = [
            self.outage_mux.resolve_signal(case, decision_ts=decision_ts).to_dict()
            for case in telemetry_cases
        ]

        # Zero-variance Welford test
        const_model = fit_historical_window(
            records=[
                {"event_ts": "2026-12-06T05:00:00Z", "headway_sec": 300.0, "dwell_sec": 45.0, "turnaround_sec": 240.0, "speed_limit_kph": 35.0},
                {"event_ts": "2026-12-06T05:05:00Z", "headway_sec": 300.0, "dwell_sec": 45.0, "turnaround_sec": 240.0, "speed_limit_kph": 35.0},
            ],
            fit_cutoff_ts="2026-12-06T06:00:00Z",
            config=self.welford_cfg,
        )
        zero_var_norm = standardize_features(const_model, {"headway_sec": 305.0, "dwell_sec": 45.0}).to_dict()

        # Optimistic lock conflict + DAG cycle rejection
        stale_error = ""
        try:
            self.upgrade_contract(
                expected_version=0,
                schema_family="v3",
                payload={"x": 1},
                dag_edges={"depot_stream_guard": []},
            )
        except StaleContractVersionError as exc:
            stale_error = str(exc)

        cycle_error = ""
        try:
            cyclic_dag = contracts_sample.get("cyclic_dag_example") or {"a": ["b"], "b": ["a"]}
            active = self.contract_vault.get_active_contract()
            self.upgrade_contract(
                expected_version=active.version,
                schema_family="v3",
                payload={"x": 2},
                dag_edges=cyclic_dag,
            )
        except CyclicContractDagError as exc:
            cycle_error = str(exc)

        drift_slice = outage_sample.get("drift_eval_zero_pos") or {}
        exp_vals = drift_slice.get("expected_values", [300.0, 320.0, 340.0])
        act_vals = drift_slice.get("actual_values", [310.0, 330.0, 350.0])
        drift_report = self.evaluate_drift(
            expected_frames=[{"headway_sec": v} for v in exp_vals],
            actual_frames=[{"headway_sec": v, "tier": "L3_BASELINE"} for v in act_vals],
            feature_names=("headway_sec",),
            y_true=drift_slice.get("y_true", [0, 0, 0]),
            y_score=drift_slice.get("y_score", [0.1, 0.2, 0.3]),
        )

        return {
            "mode": "degraded",
            "dirty_stream": dirty_stream_res,
            "mux_outcomes": mux_outcomes,
            "zero_var_welford": zero_var_norm,
            "stale_lock_rejected": stale_error,
            "cyclic_dag_rejected": cycle_error,
            "drift_zero_pos_report": drift_report,
        }
