"""Trial allocation persistence and idempotent shipment write-off confirmation subpackage."""

from .confirm_engine import (
    FulfillmentConfirmEngine,
    RetentionDecision,
    SOURCE_REALLOCATED,
    SOURCE_RETAINED,
    SOURCE_RETAINED_PARTIAL,
    build_writeoff_no,
)
from .contracts import (
    StockBatchBalance,
    StockReconciliationSummary,
    TrialAllocationPlan,
    WriteOffLine,
    WriteOffOrder,
)
from .fulfillment_store import FulfillmentStore
from .service import FulfillmentConfirmService

__all__ = [
    "FulfillmentConfirmEngine",
    "FulfillmentConfirmService",
    "FulfillmentStore",
    "RetentionDecision",
    "SOURCE_REALLOCATED",
    "SOURCE_RETAINED",
    "SOURCE_RETAINED_PARTIAL",
    "StockBatchBalance",
    "StockReconciliationSummary",
    "TrialAllocationPlan",
    "WriteOffLine",
    "WriteOffOrder",
    "build_writeoff_no",
]
