"""Public interface for feature contract vault, DAG validation, and cache invalidation."""

from tram_depot_feats.tram_contract_vault.contracts import (
    ContractMutationResult,
    ContractNotFoundError,
    ContractVersionRecord,
    CyclicContractDagError,
    StaleContractVersionError,
)
from tram_depot_feats.tram_contract_vault.service import (
    TramContractVault,
    compute_config_hash,
    validate_dag_acyclic,
)

__all__ = [
    "ContractMutationResult",
    "ContractNotFoundError",
    "ContractVersionRecord",
    "CyclicContractDagError",
    "StaleContractVersionError",
    "TramContractVault",
    "compute_config_hash",
    "validate_dag_acyclic",
]
