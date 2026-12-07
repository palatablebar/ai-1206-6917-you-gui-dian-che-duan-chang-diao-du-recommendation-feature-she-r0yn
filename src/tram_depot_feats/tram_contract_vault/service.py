"""SQLite WAL optimistic-locking contract vault, DAG cycle detector, and broadcast invalidator."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence

from tram_depot_feats.depot_feat_audit import DepotFeatureAuditLedger
from tram_depot_feats.signal_outage_mux import SignalOutageMultiplexer
from tram_depot_feats.turnout_schema_bridge import TurnoutSchemaBridge
from tram_depot_feats.tram_contract_vault.contracts import (
    ContractMutationResult,
    ContractNotFoundError,
    ContractVersionRecord,
    CyclicContractDagError,
    StaleContractVersionError,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_config_hash(
    payload: Mapping[str, Any],
    dag_edges: Mapping[str, Sequence[str]],
    epoch_salt: str = "",
) -> str:
    """Compute deterministic SHA-256 config_hash over contract payload, DAG, and epoch."""
    normalized_dag = {
        str(node): sorted(str(dep) for dep in deps)
        for node, deps in sorted(dag_edges.items(), key=lambda kv: str(kv[0]))
    }
    canonical = json.dumps(
        {
            "payload": payload,
            "dag_edges": normalized_dag,
            "epoch_salt": epoch_salt,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def validate_dag_acyclic(dag_edges: Mapping[str, Sequence[str]]) -> list[str]:
    """Validate feature lineage DAG via 3-color DFS and return topological order."""
    adjacency: dict[str, list[str]] = {}
    all_nodes: set[str] = set()
    for node, deps in dag_edges.items():
        node_name = str(node)
        all_nodes.add(node_name)
        cleaned_deps = [str(d) for d in deps]
        adjacency[node_name] = cleaned_deps
        for dep in cleaned_deps:
            all_nodes.add(dep)
            adjacency.setdefault(dep, [])

    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    topo_order: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(adjacency.get(node, [])):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                idx = stack.index(dep)
                cycle = " -> ".join(stack[idx:] + [dep])
                raise CyclicContractDagError(f"cyclic feature lineage detected: {cycle}")
            if dep_state == 0:
                _dfs(dep)
        stack.pop()
        state[node] = 2
        topo_order.append(node)

    for node in sorted(all_nodes):
        if state.get(node, 0) == 0:
            _dfs(node)

    return topo_order


class TramContractVault:
    """Manages contract versions in SQLite WAL and broadcasts config_hash invalidation."""

    def __init__(
        self,
        db_path: str | Path,
        schema_bridge: TurnoutSchemaBridge | None = None,
        outage_mux: SignalOutageMultiplexer | None = None,
        audit_ledger: DepotFeatureAuditLedger | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._schema_bridge = schema_bridge
        self._outage_mux = outage_mux
        self._audit_ledger = audit_ledger
        self._ensure_tables()

    def attach_downstream(
        self,
        schema_bridge: TurnoutSchemaBridge | None = None,
        outage_mux: SignalOutageMultiplexer | None = None,
        audit_ledger: DepotFeatureAuditLedger | None = None,
    ) -> None:
        """Bind downstream modules that must be invalidated on contract mutations."""
        if schema_bridge is not None:
            self._schema_bridge = schema_bridge
        if outage_mux is not None:
            self._outage_mux = outage_mux
        if audit_ledger is not None:
            self._audit_ledger = audit_ledger

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_tables(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contract_versions (
                    version INTEGER PRIMARY KEY,
                    schema_family TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    dag_edges_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS active_contract_pointer (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    active_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    mutation_seq INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
        finally:
            conn.close()

    def _broadcast_invalidation(self, new_config_hash: str) -> tuple[tuple[str, ...], dict[str, int]]:
        targets: list[str] = []
        cleared: dict[str, int] = {}
        if self._schema_bridge is not None:
            cleared["turnout_schema_bridge"] = self._schema_bridge.invalidate_cache(new_config_hash)
            targets.append("turnout_schema_bridge")
        if self._outage_mux is not None:
            cleared["signal_outage_mux"] = self._outage_mux.invalidate_cache(new_config_hash)
            targets.append("signal_outage_mux")
        if self._audit_ledger is not None:
            cleared["depot_feat_audit"] = self._audit_ledger.invalidate_cache(new_config_hash)
            targets.append("depot_feat_audit")
        return tuple(targets), cleared

    def _row_to_record(self, row: sqlite3.Row) -> ContractVersionRecord:
        return ContractVersionRecord(
            version=int(row["version"]),
            schema_family=str(row["schema_family"]),
            config_hash=str(row["config_hash"]),
            payload=json.loads(row["payload_json"]),
            dag_edges=json.loads(row["dag_edges_json"]),
            status=str(row["status"]),
            actor=str(row["actor"]),
            note=str(row["note"]),
            created_at=str(row["created_at"]),
        )

    def get_active_contract(self) -> ContractVersionRecord:
        """Return currently active contract version record."""
        conn = self._connect()
        try:
            ptr = conn.execute(
                "SELECT active_version, config_hash FROM active_contract_pointer WHERE id = 1"
            ).fetchone()
            if ptr is None:
                raise ContractNotFoundError("no active contract registered")
            row = conn.execute(
                "SELECT * FROM contract_versions WHERE version = ?",
                (int(ptr["active_version"]),),
            ).fetchone()
            if row is None:
                raise ContractNotFoundError(f"active version {ptr['active_version']} missing")
            rec = self._row_to_record(row)
            return ContractVersionRecord(
                version=rec.version,
                schema_family=rec.schema_family,
                config_hash=str(ptr["config_hash"]),
                payload=rec.payload,
                dag_edges=rec.dag_edges,
                status=rec.status,
                actor=rec.actor,
                note=rec.note,
                created_at=rec.created_at,
            )
        finally:
            conn.close()

    def list_versions(self) -> list[ContractVersionRecord]:
        """List all stored contract versions ordered monotonically."""
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM contract_versions ORDER BY version ASC").fetchall()
            return [self._row_to_record(r) for r in rows]
        finally:
            conn.close()

    def bootstrap_if_empty(
        self,
        schema_family: str,
        payload: Mapping[str, Any],
        dag_edges: Mapping[str, Sequence[str]],
        actor: str = "bootstrap",
        note: str = "initial contract",
    ) -> ContractVersionRecord:
        """Insert version 1 if vault has no active contract yet."""
        validate_dag_acyclic(dag_edges)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ptr = conn.execute(
                "SELECT active_version FROM active_contract_pointer WHERE id = 1"
            ).fetchone()
            if ptr is not None:
                conn.execute("COMMIT")
                active = self.get_active_contract()
                self._broadcast_invalidation(active.config_hash)
                return active

            now = _utc_now_iso()
            normalized_dag = {str(k): list(v) for k, v in dag_edges.items()}
            cfg_hash = compute_config_hash(payload, normalized_dag, epoch_salt="v1:seq1")
            conn.execute(
                """
                INSERT INTO contract_versions (
                    version, schema_family, config_hash, payload_json, dag_edges_json,
                    status, actor, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    schema_family,
                    cfg_hash,
                    json.dumps(payload, sort_keys=True, ensure_ascii=False),
                    json.dumps(normalized_dag, sort_keys=True, ensure_ascii=False),
                    "ACTIVE",
                    actor,
                    note,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO active_contract_pointer (id, active_version, config_hash, mutation_seq, updated_at)
                VALUES (1, 1, ?, 1, ?)
                """,
                (cfg_hash, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        self._broadcast_invalidation(cfg_hash)
        return self.get_active_contract()

    def upgrade_contract(
        self,
        expected_version: int,
        schema_family: str,
        payload: Mapping[str, Any],
        dag_edges: Mapping[str, Sequence[str]],
        actor: str = "dispatcher",
        note: str = "schema upgrade",
    ) -> ContractMutationResult:
        """Upgrade feature contract under SQLite BEGIN IMMEDIATE optimistic lock."""
        validate_dag_acyclic(dag_edges)
        normalized_dag = {str(k): list(v) for k, v in dag_edges.items()}
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ptr = conn.execute(
                "SELECT active_version, config_hash, mutation_seq FROM active_contract_pointer WHERE id = 1"
            ).fetchone()
            if ptr is None:
                raise ContractNotFoundError("contract vault is empty; bootstrap required")
            current_ver = int(ptr["active_version"])
            prev_hash = str(ptr["config_hash"])
            next_seq = int(ptr["mutation_seq"]) + 1
            if int(expected_version) != current_ver:
                raise StaleContractVersionError(
                    f"optimistic lock conflict: expected_version={expected_version}, active_version={current_ver}"
                )

            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_v FROM contract_versions").fetchone()
            new_version = int(max_row["max_v"]) + 1
            new_hash = compute_config_hash(payload, normalized_dag, epoch_salt=f"v{new_version}:seq{next_seq}")
            now = _utc_now_iso()

            conn.execute(
                "UPDATE contract_versions SET status = 'SUPERSEDED' WHERE version = ?",
                (current_ver,),
            )
            conn.execute(
                """
                INSERT INTO contract_versions (
                    version, schema_family, config_hash, payload_json, dag_edges_json,
                    status, actor, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_version,
                    schema_family,
                    new_hash,
                    json.dumps(payload, sort_keys=True, ensure_ascii=False),
                    json.dumps(normalized_dag, sort_keys=True, ensure_ascii=False),
                    "ACTIVE",
                    actor,
                    note,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE active_contract_pointer
                SET active_version = ?, config_hash = ?, mutation_seq = ?, updated_at = ?
                WHERE id = 1
                """,
                (new_version, new_hash, next_seq, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        targets, cleared = self._broadcast_invalidation(new_hash)
        return ContractMutationResult(
            action="UPGRADE",
            previous_version=current_ver,
            active_version=new_version,
            previous_hash=prev_hash,
            new_config_hash=new_hash,
            invalidated_targets=targets,
            cleared_entries=cleared,
        )

    def rollback_contract(
        self,
        target_version: int,
        expected_version: int,
        actor: str = "dispatcher",
        note: str = "rollback",
    ) -> ContractMutationResult:
        """Roll back active contract pointer to target_version and invalidate downstream caches."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            ptr = conn.execute(
                "SELECT active_version, config_hash, mutation_seq FROM active_contract_pointer WHERE id = 1"
            ).fetchone()
            if ptr is None:
                raise ContractNotFoundError("contract vault is empty")
            current_ver = int(ptr["active_version"])
            prev_hash = str(ptr["config_hash"])
            next_seq = int(ptr["mutation_seq"]) + 1
            if int(expected_version) != current_ver:
                raise StaleContractVersionError(
                    f"optimistic lock conflict: expected_version={expected_version}, active_version={current_ver}"
                )
            target_row = conn.execute(
                "SELECT * FROM contract_versions WHERE version = ?",
                (int(target_version),),
            ).fetchone()
            if target_row is None:
                raise ContractNotFoundError(f"target contract version {target_version} does not exist")

            target_rec = self._row_to_record(target_row)
            validate_dag_acyclic(target_rec.dag_edges)
            new_hash = compute_config_hash(
                target_rec.payload,
                target_rec.dag_edges,
                epoch_salt=f"rollback:v{target_version}:seq{next_seq}",
            )
            now = _utc_now_iso()

            conn.execute(
                "UPDATE contract_versions SET status = 'ROLLED_BACK' WHERE version = ?",
                (current_ver,),
            )
            conn.execute(
                "UPDATE contract_versions SET status = 'ACTIVE' WHERE version = ?",
                (int(target_version),),
            )
            conn.execute(
                """
                UPDATE active_contract_pointer
                SET active_version = ?, config_hash = ?, mutation_seq = ?, updated_at = ?
                WHERE id = 1
                """,
                (int(target_version), new_hash, next_seq, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        targets, cleared = self._broadcast_invalidation(new_hash)
        return ContractMutationResult(
            action="ROLLBACK",
            previous_version=current_ver,
            active_version=int(target_version),
            previous_hash=prev_hash,
            new_config_hash=new_hash,
            invalidated_targets=targets,
            cleared_entries=cleared,
        )
