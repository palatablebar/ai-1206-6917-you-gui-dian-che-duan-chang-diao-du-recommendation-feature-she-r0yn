"""End-to-end integration tests for tram_depot_feats hub, CLI, and HTTP API."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tram_depot_feats import TramFeatureHub
from tram_depot_feats.cli import main as cli_main
from tram_depot_feats.http_server import create_http_server


class TestEndToEndTramDepotFeats(unittest.TestCase):
    """Verifies full pipeline orchestration, cache invalidation, HTTP API, and CLI flows."""

    def _project_root(self) -> Path:
        return Path(__file__).resolve().parents[1]

    def _make_hub(self, tmpdir: str) -> TramFeatureHub:
        root = self._project_root()
        return TramFeatureHub(
            db_path=Path(tmpdir) / "depot.sqlite3",
            policy_path=root / "configs" / "tram_feature_policy.json",
            baseline_path=root / "configs" / "depot_baseline_stats.json",
        )

    def test_end_to_end_dirty_stream_and_schema_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            frame = hub.assemble_frame(
                {
                    "tram_id": "００４２\u200b",
                    "depot_track": "T-01",
                    "decision_ts": "2026-12-06T07:30:00Z",
                    "events": [
                        {
                            "event_ts": "2026-12-06T07:20:00Z",
                            "headway_sec": 315.0,
                            "dwell_sec": -999,
                            "turnaround_sec": 250.0,
                            "future_on_time_rate": 0.99,
                        },
                        {
                            "event_ts": "2026-12-06T07:35:00Z",
                            "headway_sec": 999.0,
                            "dwell_sec": 120.0,
                            "realized_punctuality_label": 1,
                        },
                    ],
                    "interlocking": {
                        "schema_version": "v1",
                        "track_id": "T-01",
                        "turnout_position": 0,
                        "occupancy_code": 0,
                        "aspect_signal": "G",
                        "route_locked": True,
                        "speed_limit_kph": 35.0,
                    },
                }
            )
            self.assertEqual(frame["tram_id"], "0042")
            self.assertEqual(frame["stream_guard"]["dropped_future_count"], 1)
            self.assertEqual(frame["interlocking"]["source_version"], "v1")
            self.assertEqual(frame["interlocking"]["target_version"], "v3")
            self.assertTrue(hub.audit_ledger.verify_hash_chain().valid)

    def test_batch_assembly_maintains_single_vs_batch_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            res = hub.assemble_batch(
                [
                    {
                        "tram_id": "0001",
                        "depot_track": "T-01",
                        "decision_ts": "2026-12-06T07:30:00Z",
                        "events": [{"event_ts": "2026-12-06T07:20:00Z", "headway_sec": 310.0, "dwell_sec": 45.0, "turnaround_sec": 240.0}],
                    },
                    {
                        "tram_id": "0002",
                        "depot_track": "T-02",
                        "decision_ts": "2026-12-06T07:30:00Z",
                        "events": [
                            {"event_ts": "2026-12-06T07:10:00Z", "headway_sec": 330.0, "dwell_sec": 48.0, "turnaround_sec": 260.0},
                            {"event_ts": "2026-12-06T07:20:00Z", "headway_sec": 340.0, "dwell_sec": 50.0, "turnaround_sec": 265.0},
                            {"event_ts": "2026-12-06T07:28:00Z", "headway_sec": 335.0, "dwell_sec": 47.0, "turnaround_sec": 258.0},
                        ],
                    },
                ]
            )
            self.assertTrue(res["parity_report"]["within_tolerance"])
            self.assertLess(res["parity_report"]["max_abs_diff"], 1e-6)

    def test_contract_upgrade_invalidates_three_downstream_modules_and_exports_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            hub.assemble_frame({"tram_id": "0007", "depot_track": "T-01", "decision_ts": "2026-12-06T07:30:00Z"})
            hub.audit_ledger.get_summary()
            self.assertEqual(hub.schema_bridge.cache_size, 1)
            self.assertEqual(hub.outage_mux.neighbor_cache_size, 1)
            self.assertTrue(hub.audit_ledger.summary_cached)

            active = hub.contract_vault.get_active_contract()
            upgrade = hub.upgrade_contract(
                expected_version=active.version,
                schema_family="v3",
                payload=dict(active.payload, release="rev-2"),
                dag_edges=active.dag_edges,
            )
            self.assertEqual(
                set(upgrade["invalidated_targets"]),
                {"turnout_schema_bridge", "signal_outage_mux", "depot_feat_audit"},
            )
            self.assertEqual(hub.schema_bridge.cache_size, 0)
            self.assertEqual(hub.outage_mux.neighbor_cache_size, 0)
            self.assertFalse(hub.audit_ledger.summary_cached)

            export_file = Path(tmpdir) / "audit_out.json"
            receipt = hub.export_audit(export_file)
            self.assertTrue(export_file.is_file())
            self.assertTrue(receipt["chain_valid"])

    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._project_root()
            db_path = str(Path(tmpdir) / "cli.sqlite3")
            export_path = str(Path(tmpdir) / "cli_audit.json")
            rc_demo = cli_main(
                [
                    "--db-path",
                    db_path,
                    "--policy-path",
                    str(root / "configs" / "tram_feature_policy.json"),
                    "--baseline-path",
                    str(root / "configs" / "depot_baseline_stats.json"),
                    "demo",
                    "--export-path",
                    export_path,
                ]
            )
            self.assertEqual(rc_demo, 0)
            self.assertTrue(Path(export_path).is_file())

            rc_deg = cli_main(
                [
                    "--db-path",
                    db_path,
                    "--policy-path",
                    str(root / "configs" / "tram_feature_policy.json"),
                    "--baseline-path",
                    str(root / "configs" / "depot_baseline_stats.json"),
                    "degraded",
                ]
            )
            self.assertEqual(rc_deg, 0)

    def test_http_server_health_feature_and_stale_lock_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            server = create_http_server(hub, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                req = Request(
                    f"http://127.0.0.1:{port}/api/features/frame",
                    data=json.dumps({"tram_id": "0018", "depot_track": "T-01"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=3) as resp:
                    frame = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(frame["tram_id"], "0018")

                stale_req = Request(
                    f"http://127.0.0.1:{port}/api/contract/upgrade",
                    data=json.dumps({"expected_version": 999, "payload": {}, "dag_edges": {"a": []}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(stale_req, timeout=3)
                self.assertEqual(ctx.exception.code, 409)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_audit_ledger_survives_hub_restart_via_wal_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "persist.sqlite3"
            root = self._project_root()
            hub1 = TramFeatureHub(
                db_path=db_path,
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            hub1.assemble_frame({"tram_id": "0099", "depot_track": "T-02"})
            count1 = len(hub1.audit_ledger.list_entries())

            hub2 = TramFeatureHub(
                db_path=db_path,
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            entries2 = hub2.audit_ledger.list_entries()
            self.assertEqual(len(entries2), count1)
            self.assertTrue(hub2.audit_ledger.verify_hash_chain().valid)

    def test_feature_frame_exposes_neighbor_source_track_and_calibration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hub = self._make_hub(tmpdir)
            # T-01 live frame seeds the neighbor cache through the real pipeline
            hub.assemble_frame(
                {"tram_id": "0021", "depot_track": "T-01", "decision_ts": "2026-12-06T07:30:00Z"}
            )
            frame = hub.assemble_frame(
                {
                    "tram_id": "0022",
                    "depot_track": "T-02",
                    "decision_ts": "2026-12-06T07:30:00Z",
                    "telemetry": {
                        "track_id": "T-02",
                        "observed_ts": "2026-12-06T07:05:00Z",
                        "stream_alive": False,
                    },
                }
            )
            mux_block = frame["signal_mux"]
            self.assertEqual(mux_block["tier"], "L2_NEIGHBOR")
            self.assertEqual(mux_block["source_track_id"], "T-01")
            self.assertEqual(mux_block["calibration"]["method"], "baseline_offset_shrink")
            self.assertEqual(mux_block["calibration"]["selected_track_id"], "T-01")
            self.assertTrue(mux_block["neighbor_candidates"])
            self.assertEqual(
                {c["track_id"] for c in mux_block["neighbor_candidates"]},
                {"T-01", "T-03"},
            )
            self.assertEqual(frame["config_hash"], hub.contract_vault.get_active_contract().config_hash)

    def test_neighbor_cache_recovers_from_wal_after_hub_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "mux_persist.sqlite3"
            root = self._project_root()
            hub1 = TramFeatureHub(
                db_path=db_path,
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            hub1.assemble_frame(
                {"tram_id": "0031", "depot_track": "T-01", "decision_ts": "2026-12-06T07:30:00Z"}
            )
            self.assertEqual(hub1.outage_mux.neighbor_cache_size, 1)

            hub2 = TramFeatureHub(
                db_path=db_path,
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            # Same contract: the unexpired neighbor cache is rehydrated from WAL
            self.assertEqual(hub2.outage_mux.neighbor_cache_size, 1)
            frame = hub2.assemble_frame(
                {
                    "tram_id": "0032",
                    "depot_track": "T-02",
                    "decision_ts": "2026-12-06T07:30:00Z",
                    "telemetry": {
                        "track_id": "T-02",
                        "observed_ts": "2026-12-06T07:05:00Z",
                        "stream_alive": False,
                    },
                }
            )
            self.assertEqual(frame["signal_mux"]["tier"], "L2_NEIGHBOR")
            self.assertEqual(frame["signal_mux"]["source_track_id"], "T-01")

    def test_contract_switch_purges_legacy_neighbor_cache_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "mux_switch.sqlite3"
            root = self._project_root()
            hub1 = TramFeatureHub(
                db_path=db_path,
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            hub1.assemble_frame(
                {"tram_id": "0041", "depot_track": "T-01", "decision_ts": "2026-12-06T07:30:00Z"}
            )
            active = hub1.contract_vault.get_active_contract()
            upgrade = hub1.upgrade_contract(
                expected_version=active.version,
                schema_family="v3",
                payload=dict(active.payload, release="rev-mux"),
                dag_edges=active.dag_edges,
            )
            self.assertEqual(hub1.outage_mux.neighbor_cache_size, 0)
            legacy_rows = hub1.wal_store.load_neighbor_cache_entries(active.config_hash)
            self.assertEqual(legacy_rows, [])

            hub2 = TramFeatureHub(
                db_path=db_path,
                policy_path=root / "configs" / "tram_feature_policy.json",
                baseline_path=root / "configs" / "depot_baseline_stats.json",
            )
            self.assertEqual(hub2.outage_mux.active_config_hash, upgrade["new_config_hash"])
            self.assertEqual(hub2.outage_mux.neighbor_cache_size, 0)
            frame = hub2.assemble_frame(
                {
                    "tram_id": "0042",
                    "depot_track": "T-02",
                    "decision_ts": "2026-12-06T07:30:00Z",
                    "telemetry": {
                        "track_id": "T-02",
                        "observed_ts": "2026-12-06T07:05:00Z",
                        "stream_alive": False,
                    },
                }
            )
            self.assertEqual(frame["signal_mux"]["tier"], "L3_BASELINE")
            self.assertEqual(frame["signal_mux"]["config_hash"], upgrade["new_config_hash"])
