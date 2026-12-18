"""Runtime kernel for unattended multi-vendor coordination (slice 0).

The kernel starts with the ledger: an append-only event log that is the only
source of runtime truth, plus a disposable sqlite index derived from it.
"""
from .ledger import (
    EVENT_TYPES,
    EVENT_VERSION,
    EVIDENCE_VERDICTS,
    RECEIPTS,
    TASK_STATES,
    AppendResult,
    FencedError,
    IdempotencyConflict,
    InvariantError,
    Ledger,
    LedgerError,
    Projection,
    SchemaError,
    TransitionError,
    auto_retry_allowed,
    new_ulid,
    validate_envelope,
)
from .do_runner import (
    build_prompt,
    evaluate_criteria,
    parse_criteria,
    parse_duration,
    run_task,
)

__all__ = [
    "EVENT_VERSION",
    "EVENT_TYPES",
    "TASK_STATES",
    "RECEIPTS",
    "EVIDENCE_VERDICTS",
    "Ledger",
    "AppendResult",
    "Projection",
    "LedgerError",
    "SchemaError",
    "IdempotencyConflict",
    "InvariantError",
    "TransitionError",
    "FencedError",
    "new_ulid",
    "validate_envelope",
    "auto_retry_allowed",
    "run_task",
    "build_prompt",
    "parse_criteria",
    "parse_duration",
    "evaluate_criteria",
]
