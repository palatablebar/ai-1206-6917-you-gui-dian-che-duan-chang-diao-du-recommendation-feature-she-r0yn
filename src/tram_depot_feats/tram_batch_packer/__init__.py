"""Public interface for mask-isolated dynamic tram batch packing."""

from tram_depot_feats.tram_batch_packer.contracts import (
    BatchParityReport,
    PackedDispatchBatch,
    PackedTramProjection,
    TramSequenceItem,
)
from tram_depot_feats.tram_batch_packer.service import (
    masked_pool_and_project,
    pack_masked_batch,
    verify_single_vs_batch_parity,
)

__all__ = [
    "BatchParityReport",
    "PackedDispatchBatch",
    "PackedTramProjection",
    "TramSequenceItem",
    "masked_pool_and_project",
    "pack_masked_batch",
    "verify_single_vs_batch_parity",
]
