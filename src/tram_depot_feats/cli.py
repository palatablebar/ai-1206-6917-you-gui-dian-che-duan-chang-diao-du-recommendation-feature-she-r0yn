"""Command-line entrypoint for tram_depot_feats."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Sequence

from tram_depot_feats.feature_hub import TramFeatureHub
from tram_depot_feats.http_server import run_http_server
from tram_depot_feats.tram_contract_vault import (
    ContractNotFoundError,
    CyclicContractDagError,
    StaleContractVersionError,
)


def _build_hub(args: argparse.Namespace) -> TramFeatureHub:
    return TramFeatureHub(
        db_path=args.db_path,
        policy_path=args.policy_path,
        baseline_path=args.baseline_path,
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI parser with demo, degraded, assemble, contract, drift, and serve commands."""
    parser = argparse.ArgumentParser(
        prog="tram_depot_feats",
        description="Tram depot feature versioning, stream guard, and signal outage fallback CLI",
    )
    parser.add_argument(
        "--db-path",
        default=os.environ.get("TRAM_DB_PATH", "/tmp/tram_depot_feats.sqlite3"),
        help="SQLite WAL path",
    )
    parser.add_argument(
        "--policy-path",
        default=os.environ.get("TRAM_POLICY_PATH"),
        help="Path to tram feature policy JSON",
    )
    parser.add_argument(
        "--baseline-path",
        default=os.environ.get("TRAM_BASELINE_PATH"),
        help="Path to depot baseline stats JSON",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    demo_p = sub.add_parser("demo", help="Run clean feature assembly, batch parity, upgrade, and export demo")
    demo_p.add_argument(
        "--export-path",
        default=os.environ.get("TRAM_AUDIT_EXPORT_PATH", "/tmp/tram_depot_audit_snapshot.json"),
    )

    sub.add_parser("degraded", help="Run dirty stream, zero-variance Welford, outage fallback, and OOD demo")

    asm_p = sub.add_parser("assemble", help="Assemble a feature frame from JSON file or inline tram ID")
    asm_p.add_argument("--request-file", help="Path to request JSON")
    asm_p.add_argument("--tram-id", default="0042")
    asm_p.add_argument("--track-id", default="T-01")
    asm_p.add_argument("--decision-ts", default="2026-12-06T07:30:00Z")

    ctr_p = sub.add_parser("contract", help="Inspect, upgrade, or rollback feature contracts")
    ctr_sub = ctr_p.add_subparsers(dest="contract_action", required=True)
    ctr_sub.add_parser("active", help="Show active contract")
    up_p = ctr_sub.add_parser("upgrade", help="Upgrade active contract")
    up_p.add_argument("--expected-version", type=int, required=True)
    up_p.add_argument("--schema-family", default="v3")
    up_p.add_argument("--note", default="cli upgrade")
    rb_p = ctr_sub.add_parser("rollback", help="Rollback to prior version")
    rb_p.add_argument("--target-version", type=int, required=True)
    rb_p.add_argument("--expected-version", type=int, required=True)
    rb_p.add_argument("--note", default="cli rollback")

    drift_p = sub.add_parser("drift", help="Run offline PSI drift and outage evaluation")
    drift_p.add_argument("--eval-file", help="Optional JSON file containing expected_frames and actual_frames")

    srv_p = sub.add_parser("serve", help="Run HTTP JSON API server")
    srv_p.add_argument("--host", default=os.environ.get("TRAM_HOST", "0.0.0.0"))
    srv_p.add_argument("--port", type=int, default=int(os.environ.get("TRAM_PORT", "8000")))

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute CLI subcommand and emit structured JSON output."""
    parser = build_parser()
    args = parser.parse_args(argv)
    hub = _build_hub(args)

    if args.command == "demo":
        out = hub.run_demo(export_path=args.export_path)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "degraded":
        out = hub.run_degraded_demo()
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "assemble":
        if args.request_file:
            req = json.loads(Path(args.request_file).read_text(encoding="utf-8"))
        else:
            req = {
                "tram_id": args.tram_id,
                "depot_track": args.track_id,
                "decision_ts": args.decision_ts,
                "events": [
                    {
                        "event_ts": "2026-12-06T07:20:00Z",
                        "headway_sec": 320.0,
                        "dwell_sec": 45.0,
                        "turnaround_sec": 250.0,
                    }
                ],
            }
        out = hub.assemble_frame(req)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "contract":
        try:
            if args.contract_action == "active":
                out = hub.contract_vault.get_active_contract().to_dict()
            elif args.contract_action == "upgrade":
                active = hub.contract_vault.get_active_contract()
                out = hub.upgrade_contract(
                    expected_version=args.expected_version,
                    schema_family=args.schema_family,
                    payload=dict(active.payload, cli_note=args.note),
                    dag_edges=active.dag_edges,
                    actor="cli",
                    note=args.note,
                )
            else:
                out = hub.rollback_contract(
                    target_version=args.target_version,
                    expected_version=args.expected_version,
                    actor="cli",
                    note=args.note,
                )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        except (StaleContractVersionError, CyclicContractDagError, ContractNotFoundError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2

    if args.command == "drift":
        if args.eval_file:
            payload = json.loads(Path(args.eval_file).read_text(encoding="utf-8"))
            out = hub.evaluate_drift(
                expected_frames=payload.get("expected_frames", []),
                actual_frames=payload.get("actual_frames", []),
                y_true=payload.get("y_true", ()),
                y_score=payload.get("y_score", ()),
            )
        else:
            out = hub.evaluate_drift(
                expected_frames=[{"headway_sec": 300.0 + i * 10.0} for i in range(6)],
                actual_frames=[{"headway_sec": 310.0 + i * 10.0, "tier": "L1_LIVE"} for i in range(6)],
                feature_names=("headway_sec",),
                y_true=[0, 1, 0, 1, 0, 1],
                y_score=[0.2, 0.8, 0.3, 0.7, 0.4, 0.9],
            )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "serve":
        run_http_server(hub=hub, host=args.host, port=args.port)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
