"""Public contracts for persisted rewrite receipts, version lineage, and rollback reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class AuditEventType(str, Enum):
    """Category of persisted audit record in the rewrite ledger."""

    REWRITE_ALLOWED = "REWRITE_ALLOWED"
    REWRITE_RX_GATED = "REWRITE_RX_GATED"
    BLOCK_EMBARGO_ISSUED = "BLOCK_EMBARGO_ISSUED"
    OOD_DEFERRED = "OOD_DEFERRED"


@dataclass(frozen=True)
class ModuleLineageStage:
    """Single stage trace capturing one module's contribution to the rewrite outcome."""

    module_name: str
    status: str
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "module_name": self.module_name,
            "status": self.status,
            "summary": dict(self.summary),
        }


@dataclass(frozen=True)
class RewriteReceipt:
    """Tamper-evident persisted receipt binding a search query to its dictionary version and decision."""

    receipt_id: str
    request_id: str
    user_id: str
    channel: str
    event_type: AuditEventType
    raw_query: str
    normalized_query: str
    lexicon_version_id: str
    lexicon_fingerprint: str
    compliance_action: str
    block_notice_code: str
    confidence_score: float
    expanded_terms: tuple[str, ...]
    dosage_keys: tuple[str, ...]
    query_dsl: str
    lineage: tuple[ModuleLineageStage, ...]
    prev_chain_hash: str
    chain_hash: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "request_id": self.request_id,
            "user_id": self.user_id,
            "channel": self.channel,
            "event_type": self.event_type.value,
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "lexicon_version_id": self.lexicon_version_id,
            "lexicon_fingerprint": self.lexicon_fingerprint,
            "compliance_action": self.compliance_action,
            "block_notice_code": self.block_notice_code,
            "confidence_score": round(self.confidence_score, 4),
            "expanded_terms": list(self.expanded_terms),
            "dosage_keys": list(self.dosage_keys),
            "query_dsl": self.query_dsl,
            "lineage": [stage.to_dict() for stage in self.lineage],
            "prev_chain_hash": self.prev_chain_hash,
            "chain_hash": self.chain_hash,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class VersionLineageSummary:
    """Aggregated audit statistics grouped by dictionary version and compliance action."""

    lexicon_version_id: str
    total_receipts: int
    by_action: dict[str, int]
    distinct_fingerprints: tuple[str, ...]
    chain_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "lexicon_version_id": self.lexicon_version_id,
            "total_receipts": self.total_receipts,
            "by_action": dict(self.by_action),
            "distinct_fingerprints": list(self.distinct_fingerprints),
            "chain_verified": self.chain_verified,
        }


@dataclass(frozen=True)
class RollbackReconciliation:
    """Comparison of pre-rollback vs post-rollback routing decisions on affected requests."""

    rollback_event_id: str
    channel: str
    rolled_back_versions: tuple[str, ...]
    restored_version_id: str
    restored_fingerprint: str
    inspected_receipts: int
    decision_deltas: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    cache_entries_invalidated: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rollback_event_id": self.rollback_event_id,
            "channel": self.channel,
            "rolled_back_versions": list(self.rolled_back_versions),
            "restored_version_id": self.restored_version_id,
            "restored_fingerprint": self.restored_fingerprint,
            "inspected_receipts": self.inspected_receipts,
            "delta_count": len(self.decision_deltas),
            "decision_deltas": list(self.decision_deltas),
            "cache_entries_invalidated": self.cache_entries_invalidated,
        }


@dataclass(frozen=True)
class PipelineOutcome:
    """Complete end-to-end rewrite result returned by the orchestrator to CLI/HTTP callers."""

    request_id: str
    receipt: RewriteReceipt
    query_tree: dict[str, Any]
    compliance: dict[str, Any]
    dosage: dict[str, Any]
    expansion: dict[str, Any]
    lexicon: dict[str, Any]
    highlights: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "receipt": self.receipt.to_dict(),
            "lexicon": dict(self.lexicon),
            "dosage": dict(self.dosage),
            "expansion": dict(self.expansion),
            "compliance": dict(self.compliance),
            "query_tree": dict(self.query_tree),
            "highlights": list(self.highlights),
        }
