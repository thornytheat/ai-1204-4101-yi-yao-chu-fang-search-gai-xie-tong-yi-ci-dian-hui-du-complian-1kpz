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

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec": self.spec.to_dict(),
            "synonym_pair_count": len(self.synonym_pairs),
            "compliance_rule_count": len(self.compliance_rules),
        }


@dataclass(frozen=True)
class CanaryResolution:
    """Resolved dictionary release for a concrete (channel, user_id, timestamp) request."""

    version_id: str
    fingerprint: str
    channel: str
    user_bucket: int
    bucket_start: int
    bucket_end: int
    evaluated_at: str
    payload: LexiconVersionPayload

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "fingerprint": self.fingerprint,
            "channel": self.channel,
            "user_bucket": self.user_bucket,
            "bucket_range": [self.bucket_start, self.bucket_end],
            "evaluated_at": self.evaluated_at,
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
        }
