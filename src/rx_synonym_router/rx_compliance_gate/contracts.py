"""Public contracts for compliance embargo decisions, block notices, and OOD calibration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ComplianceAction(str, Enum):
    """Enforced search routing action ordered by regulatory strictness."""

    BLOCK_CONTRABAND = "BLOCK_CONTRABAND"
    REQUIRE_RX_VERIFY = "REQUIRE_RX_VERIFY"
    RESTRICT_CHANNEL = "RESTRICT_CHANNEL"
    DEFER_OOD_REVIEW = "DEFER_OOD_REVIEW"
    ALLOW_OTC = "ALLOW_OTC"


class RiskCategory(str, Enum):
    """Regulatory classification attached to compliance decisions."""

    NARCOTIC_CONTROLLED = "NARCOTIC_CONTROLLED"
    PSYCHOTROPIC_CLASS1 = "PSYCHOTROPIC_CLASS1"
    PSYCHOTROPIC_CLASS2 = "PSYCHOTROPIC_CLASS2"
    ANTIBIOTIC_RX = "ANTIBIOTIC_RX"
    PRESCRIPTION_ONLY = "PRESCRIPTION_ONLY"
    OOD_UNRECOGNIZED = "OOD_UNRECOGNIZED"
    OTC_ANALGESIC = "OTC_ANALGESIC"
    OTC_GENERAL = "OTC_GENERAL"


@dataclass(frozen=True)
class CompliancePolicy:
    """Calibration parameters and priority weights for the compliance gate."""

    calibration_temperature: float = 1.35
    ood_confidence_threshold: float = 0.42
    ood_coverage_floor: float = 0.25
    max_symbol_ratio: float = 0.45
    action_priority: dict[str, int] = field(
        default_factory=lambda: {
            ComplianceAction.BLOCK_CONTRABAND.value: 100,
            ComplianceAction.REQUIRE_RX_VERIFY.value: 70,
            ComplianceAction.RESTRICT_CHANNEL.value: 50,
            ComplianceAction.DEFER_OOD_REVIEW.value: 40,
            ComplianceAction.ALLOW_OTC.value: 10,
        }
    )

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "CompliancePolicy":
        if not raw:
            return cls()
        default_priorities = cls().action_priority
        custom = raw.get("action_priority")
        merged = dict(default_priorities)
        if isinstance(custom, dict):
            for key, val in custom.items():
                merged[str(key)] = int(val)
        return cls(
            calibration_temperature=float(raw.get("calibration_temperature", 1.35)),
            ood_confidence_threshold=float(raw.get("ood_confidence_threshold", 0.42)),
            ood_coverage_floor=float(raw.get("ood_coverage_floor", 0.25)),
            max_symbol_ratio=float(raw.get("max_symbol_ratio", 0.45)),
            action_priority=merged,
        )


@dataclass(frozen=True)
class MatchedEmbargoRule:
    """Single compliance rule matched against query surface or canonical generic terms."""

    rule_id: str
    term: str
    matched_via: str
    action: ComplianceAction
    risk_category: str
    priority: int
    specificity: int
    notice_code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "term": self.term,
            "matched_via": self.matched_via,
            "action": self.action.value,
            "risk_category": self.risk_category,
            "priority": self.priority,
            "specificity": self.specificity,
            "notice_code": self.notice_code,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ConfidenceCalibration:
    """Temperature-scaled confidence and OOD diagnostic signals (TRAP-44)."""

    raw_logit: float
    temperature: float
    calibrated_confidence: float
    lexical_coverage: float
    symbol_ratio: float
    unknown_chemical_codes: int
    is_ood_rejected: bool
    ood_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_logit": round(self.raw_logit, 4),
            "temperature": round(self.temperature, 4),
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "lexical_coverage": round(self.lexical_coverage, 4),
            "symbol_ratio": round(self.symbol_ratio, 4),
            "unknown_chemical_codes": self.unknown_chemical_codes,
            "is_ood_rejected": self.is_ood_rejected,
            "ood_reasons": list(self.ood_reasons),
        }


@dataclass(frozen=True)
class BlockNotice:
    """Formal embargo block slip issued when a contraband or controlled substance query is intercepted."""

    notice_id: str
    notice_code: str
    blocking_rule_id: str
    matched_term: str
    risk_category: str
    reason: str
    lexicon_version_id: str
    lexicon_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "notice_code": self.notice_code,
            "blocking_rule_id": self.blocking_rule_id,
            "matched_term": self.matched_term,
            "risk_category": self.risk_category,
            "reason": self.reason,
            "lexicon_version_id": self.lexicon_version_id,
            "lexicon_fingerprint": self.lexicon_fingerprint,
        }


@dataclass(frozen=True)
class ComplianceVerdict:
    """Final compliance gate decision combining rule priority resolution and OOD calibration."""

    action: ComplianceAction
    is_blocked: bool
    requires_rx_verification: bool
    risk_category: str
    winning_rule: MatchedEmbargoRule | None
    matched_rules: tuple[MatchedEmbargoRule, ...]
    calibration: ConfidenceCalibration
    block_notice: BlockNotice | None
    lexicon_version_id: str
    lexicon_fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "is_blocked": self.is_blocked,
            "requires_rx_verification": self.requires_rx_verification,
            "risk_category": self.risk_category,
            "winning_rule": self.winning_rule.to_dict() if self.winning_rule else None,
            "matched_rules": [r.to_dict() for r in self.matched_rules],
            "calibration": self.calibration.to_dict(),
            "block_notice": self.block_notice.to_dict() if self.block_notice else None,
            "lexicon_version_id": self.lexicon_version_id,
            "lexicon_fingerprint": self.lexicon_fingerprint,
        }
