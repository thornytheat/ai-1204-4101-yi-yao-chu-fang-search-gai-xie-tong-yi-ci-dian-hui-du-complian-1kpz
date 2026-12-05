"""Service facade for pharmaceutical compliance embargo checks and OOD gating."""

from __future__ import annotations

from typing import Any

from rx_synonym_router.dosage_extractor.contracts import DosageExtractionResult
from rx_synonym_router.generic_expander.contracts import ExpansionResult
from rx_synonym_router.lexicon_release.contracts import CanaryResolution
from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery

from .contracts import ComplianceAction, CompliancePolicy, ComplianceVerdict
from .embargo_evaluator import evaluate_compliance


class RxComplianceGateService:
    """Public service evaluating contraband embargoes, Rx verification gates, and OOD rejection."""

    def __init__(self, policy: CompliancePolicy | None = None) -> None:
        self.policy = policy or CompliancePolicy()

    def evaluate(
        self,
        *,
        resolution: CanaryResolution,
        normalized: NormalizedQuery,
        dosage: DosageExtractionResult,
        expansion: ExpansionResult,
    ) -> ComplianceVerdict:
        """Evaluate all versioned rules and calibrated OOD confidence for a patient query."""
        return evaluate_compliance(
            resolution=resolution,
            normalized=normalized,
            dosage=dosage,
            expansion=expansion,
            policy=self.policy,
        )

    def summarize_active_rules(self, resolution: CanaryResolution) -> dict[str, Any]:
        """Summarize active compliance rules by action tier for diagnostics."""
        counts: dict[str, int] = {}
        for rule in resolution.payload.compliance_rules:
            counts[rule.action] = counts.get(rule.action, 0) + 1
        return {
            "version_id": resolution.version_id,
            "fingerprint": resolution.fingerprint,
            "total_rules": len(resolution.payload.compliance_rules),
            "by_action": counts,
        }

    def format_block_slip(self, verdict: ComplianceVerdict) -> dict[str, Any]:
        """Render a structured regulatory block notice or pass-through status."""
        if verdict.block_notice is not None:
            return {
                "blocked": True,
                "action": verdict.action.value,
                "notice": verdict.block_notice.to_dict(),
                "matched_rule_count": len(verdict.matched_rules),
            }
        if verdict.action == ComplianceAction.DEFER_OOD_REVIEW:
            return {
                "blocked": False,
                "deferred": True,
                "action": verdict.action.value,
                "ood_reasons": list(verdict.calibration.ood_reasons),
                "calibrated_confidence": round(verdict.calibration.calibrated_confidence, 4),
            }
        return {
            "blocked": False,
            "deferred": False,
            "action": verdict.action.value,
            "requires_rx_verification": verdict.requires_rx_verification,
            "risk_category": verdict.risk_category,
        }
