"""Contracts and errors for tram feature contract versioning and DAG validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class StaleContractVersionError(RuntimeError):
    """Raised on optimistic lock conflict when expected_version != active_version."""


class CyclicContractDagError(ValueError):
    """Raised when feature lineage dependency graph contains a directed cycle."""


class ContractNotFoundError(KeyError):
    """Raised when rollback or query references a non-existent contract version."""


@dataclass(frozen=True)
class ContractVersionRecord:
    """Immutable snapshot of a registered feature contract version."""

    version: int
    schema_family: str
    config_hash: str
    payload: dict[str, Any]
    dag_edges: dict[str, list[str]]
    status: str
    actor: str
    note: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize contract version record."""
        return {
            "version": self.version,
            "schema_family": self.schema_family,
            "config_hash": self.config_hash,
            "payload": dict(self.payload),
            "dag_edges": {k: list(v) for k, v in self.dag_edges.items()},
            "status": self.status,
            "actor": self.actor,
            "note": self.note,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ContractMutationResult:
    """Outcome of a contract upgrade or rollback plus downstream cache invalidation."""

    action: str
    previous_version: int
    active_version: int
    previous_hash: str
    new_config_hash: str
    invalidated_targets: tuple[str, ...]
    cleared_entries: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        """Serialize mutation result."""
        return {
            "action": self.action,
            "previous_version": self.previous_version,
            "active_version": self.active_version,
            "previous_hash": self.previous_hash,
            "new_config_hash": self.new_config_hash,
            "invalidated_targets": list(self.invalidated_targets),
            "cleared_entries": dict(self.cleared_entries),
        }
