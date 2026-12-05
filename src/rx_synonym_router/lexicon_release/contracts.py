"""Public contracts for dictionary versions, canary traffic windows, and rollback receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ReleaseStatus(str, Enum):
    """Lifecycle status of a dictionary release in the SQLite registry."""

    ACTIVE = "ACTIVE"
    ROLLED_BACK = "ROLLED_BACK"
    SUPERSEDED = "SUPERSEDED"


class VocabIsolationMode(str, Enum):
    """System-adjudicated scope of the segmentation vocabulary shared across traffic buckets.

    STRICT_VERSION (default, adjudicated): each request only sees the CJK segmentation
    hints of the single dictionary version it was routed to. Non-canary baseline traffic
    is never re-segmented by new-drug compound abbreviations, and rollback reproduces the
    historical baseline segmentation exactly (no residual vocab drift).

    SHARED_CHANNEL: every ACTIVE version on the channel contributes its vocabulary to a
    channel-wide segmentation pool. Maximises baseline compound-word hit rate but lets
    canary-only terms perturb baseline traffic and leaves post-rollback drift risk, so it
    is only retained as an explicit, policy-justified opt-in.
    """

    STRICT_VERSION = "STRICT_VERSION"
    SHARED_CHANNEL = "SHARED_CHANNEL"

    @classmethod
    def from_value(cls, raw: str | None) -> "VocabIsolationMode":
        text = (raw or "STRICT_VERSION").strip().upper()
        if text in (mode.value for mode in cls):
            return cls(text)
        raise ValueError(f"Unknown vocab isolation mode: {raw!r}")


@dataclass(frozen=True)
class VocabIsolationDecision:
    """Adjudicated vocabulary isolation scope plus the evidence behind the ruling."""

    mode: VocabIsolationMode
    rationale: str
    evidence: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "rationale": self.rationale,
            "evidence": list(self.evidence),
        }


# Default system ruling: reproducible rollback and baseline segmentation stability outweigh
# the shared-vocab baseline hit-rate gain, which is recoverable by promoting the canary
# version through the normal full-bucket release path instead of leaking its vocabulary.
DEFAULT_VOCAB_ISOLATION_DECISION = VocabIsolationDecision(
    mode=VocabIsolationMode.STRICT_VERSION,
    rationale=(
        "Segregate segmentation vocabulary strictly by resolved dictionary version: "
        "new-drug compound abbreviations stay confined to the grayscale buckets, baseline "
        "traffic keeps deterministic historical segmentation, and rollback reproduces the "
        "exact pre-canary token stream without residual drift. Baseline compound-word "
        "coverage is recovered by graduating the canary dictionary via a full-bucket release."
    ),
    evidence=(
        "TRAP-25 half-open time x bucket windows already guarantee a unique routing version per request",
        "TRAP-54 fingerprint-scoped expansion cache proves per-version content isolation is enforceable",
        "shared vocab would mutate baseline token boundaries and persist after canary rollback (drift)",
        "strict vocab makes receipts replayable against the exact version that produced them",
    ),
)


@dataclass(frozen=True)
class SynonymPairRecord:
    """Single brand/generic/chemical synonym link inside a dictionary version."""

    left: str
    right: str
    atc_code: str = ""
    otc_class: str = "UNKNOWN"

    def to_dict(self) -> dict[str, Any]:
        return {
            "left": self.left,
            "right": self.right,
            "atc_code": self.atc_code,
            "otc_class": self.otc_class,
        }

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "SynonymPairRecord":
        return cls(
            left=str(raw["left"]).strip(),
            right=str(raw["right"]).strip(),
            atc_code=str(raw.get("atc_code", "")).strip(),
            otc_class=str(raw.get("otc_class", "UNKNOWN")).strip(),
        )


@dataclass(frozen=True)
class ComplianceRuleRecord:
    """Compliance interception or Rx-verification rule bound to a dictionary version."""

    rule_id: str
    term: str
    action: str
    risk_category: str
    priority: int
    notice_code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "term": self.term,
            "action": self.action,
            "risk_category": self.risk_category,
            "priority": self.priority,
            "notice_code": self.notice_code,
            "reason": self.reason,
        }

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "ComplianceRuleRecord":
        return cls(
            rule_id=str(raw["rule_id"]).strip(),
            term=str(raw["term"]).strip(),
            action=str(raw["action"]).strip(),
            risk_category=str(raw["risk_category"]).strip(),
            priority=int(raw["priority"]),
            notice_code=str(raw["notice_code"]).strip(),
            reason=str(raw["reason"]).strip(),
        )


@dataclass(frozen=True)
class LexiconVersionSpec:
    """Metadata header of a dictionary release version."""

    version_id: str
    channel: str
    status: ReleaseStatus
    effective_from: str
    effective_to: str
    bucket_start: int
    bucket_end: int
    fingerprint: str
    release_note: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "channel": self.channel,
            "status": self.status.value,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "bucket_start": self.bucket_start,
            "bucket_end": self.bucket_end,
            "fingerprint": self.fingerprint,
            "release_note": self.release_note,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class LexiconVersionPayload:
    """Complete dictionary release including synonym edges and compliance rules."""

    spec: LexiconVersionSpec
    synonym_pairs: tuple[SynonymPairRecord, ...] = field(default_factory=tuple)
    compliance_rules: tuple[ComplianceRuleRecord, ...] = field(default_factory=tuple)
    # True when this payload was returned by an idempotent re-publish of an existing version.
    idempotent_replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec.to_dict(),
            "synonym_pair_count": len(self.synonym_pairs),
            "compliance_rule_count": len(self.compliance_rules),
            "idempotent_replayed": self.idempotent_replayed,
        }


@dataclass(frozen=True)
class CanaryResolution:
    """Resolved dictionary release for a concrete (channel, user_id, timestamp) request.

    ``segmentation_vocab`` is the immutable, already-adjudicated CJK vocabulary snapshot
    the tokenizer must use for this single rewrite. Pinning it on the resolution guarantees
    that, under concurrent re-publish/rollback, one rewrite keeps a single dictionary version
    from segmentation through to the audit receipt (no mid-flight version switch).
    """

    version_id: str
    fingerprint: str
    channel: str
    user_bucket: int
    bucket_start: int
    bucket_end: int
    evaluated_at: str
    payload: LexiconVersionPayload
    segmentation_vocab: frozenset[str] = frozenset()
    vocab_isolation: VocabIsolationDecision = DEFAULT_VOCAB_ISOLATION_DECISION
    pinned_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "fingerprint": self.fingerprint,
            "channel": self.channel,
            "user_bucket": self.user_bucket,
            "bucket_range": [self.bucket_start, self.bucket_end],
            "evaluated_at": self.evaluated_at,
            "pinned_at": self.pinned_at,
            "segmentation_vocab_size": len(self.segmentation_vocab),
            "vocab_isolation": self.vocab_isolation.to_dict(),
        }


@dataclass(frozen=True)
class RollbackReceipt:
    """Audit receipt returned after rolling back a dictionary channel to a prior version."""

    event_id: str
    channel: str
    rolled_back_versions: tuple[str, ...]
    restored_version_id: str
    restored_fingerprint: str
    reason: str
    operator: str
    rolled_back_at: str
    manifest_path: str
    # True when an identical rollback was already applied and no state changed (idempotent replay).
    idempotent_replayed: bool = False
    # Versions that became ACTIVE again because they were previously rolled back by this event.
    reactivated_versions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "channel": self.channel,
            "rolled_back_versions": list(self.rolled_back_versions),
            "restored_version_id": self.restored_version_id,
            "restored_fingerprint": self.restored_fingerprint,
            "reason": self.reason,
            "operator": self.operator,
            "rolled_back_at": self.rolled_back_at,
            "manifest_path": self.manifest_path,
            "idempotent_replayed": self.idempotent_replayed,
            "reactivated_versions": list(self.reactivated_versions),
        }


@dataclass(frozen=True)
class BucketWithdrawalReceipt:
    """Receipt for withdrawing one canary version from its buckets without touching neighbouring versions.

    Only the named version transitions ACTIVE -> ROLLED_BACK. Every other ACTIVE version on
    the channel is left byte-for-byte untouched, so a single-bucket canary pull never harms
    adjacent buckets; repeating the withdrawal is an idempotent no-op.
    """

    event_id: str
    channel: str
    withdrawn_version_id: str
    withdrawn_fingerprint: str
    withdrawn_bucket_range: tuple[int, int]
    unaffected_active_versions: tuple[str, ...]
    reason: str
    operator: str
    withdrawn_at: str
    manifest_path: str
    idempotent_replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "channel": self.channel,
            "withdrawn_version_id": self.withdrawn_version_id,
            "withdrawn_fingerprint": self.withdrawn_fingerprint,
            "withdrawn_bucket_range": list(self.withdrawn_bucket_range),
            "unaffected_active_versions": list(self.unaffected_active_versions),
            "reason": self.reason,
            "operator": self.operator,
            "withdrawn_at": self.withdrawn_at,
            "manifest_path": self.manifest_path,
            "idempotent_replayed": self.idempotent_replayed,
        }
