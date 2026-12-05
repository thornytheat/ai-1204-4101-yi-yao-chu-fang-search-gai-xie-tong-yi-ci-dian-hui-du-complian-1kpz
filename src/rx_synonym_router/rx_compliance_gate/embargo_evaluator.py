"""Priority-resolved embargo engine (TRAP-19) and calibrated OOD rejection guard (TRAP-44)."""

from __future__ import annotations

import hashlib
import math

from rx_synonym_router.dosage_extractor.contracts import DosageExtractionResult
from rx_synonym_router.generic_expander.contracts import ExpansionResult
from rx_synonym_router.lexicon_release.contracts import CanaryResolution, ComplianceRuleRecord
from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery, TokenKind

from .contracts import (
    BlockNotice,
    ComplianceAction,
    CompliancePolicy,
    ComplianceVerdict,
    ConfidenceCalibration,
    MatchedEmbargoRule,
    RiskCategory,
)

# Fallback classification rules derived from canonical group otc_class when no explicit term rule exists.
OTC_CLASS_IMPLICIT_ACTION: dict[str, tuple[ComplianceAction, str, int, str, str]] = {
    "NARCOTIC": (
        ComplianceAction.BLOCK_CONTRABAND,
        RiskCategory.NARCOTIC_CONTROLLED.value,
        99,
        "ERR_RX_IMPLICIT_NARCOTIC",
        "通用名归属麻醉药品管制类，禁止互联网检索导流",
    ),
    "PSYCHOTROPIC_1": (
        ComplianceAction.BLOCK_CONTRABAND,
        RiskCategory.PSYCHOTROPIC_CLASS1.value,
        97,
        "ERR_RX_IMPLICIT_PSY1",
        "通用名归属第一类精神药品管制类，禁止互联网交易",
    ),
    "PSYCHOTROPIC_2": (
        ComplianceAction.BLOCK_CONTRABAND,
        RiskCategory.PSYCHOTROPIC_CLASS2.value,
        94,
        "ERR_RX_IMPLICIT_PSY2",
        "通用名归属第二类精神药品网络禁售范围",
    ),
    "RX": (
        ComplianceAction.REQUIRE_RX_VERIFY,
        RiskCategory.PRESCRIPTION_ONLY.value,
        68,
        "REQ_RX_IMPLICIT_VERIFY",
        "通用名归属处方药目录，须校验处方",
    ),
}


def _parse_action(action_str: str) -> ComplianceAction:
    try:
        return ComplianceAction(action_str.strip().upper())
    except ValueError:
        return ComplianceAction.REQUIRE_RX_VERIFY


def _collect_rule_matches(
    rules: tuple[ComplianceRuleRecord, ...],
    normalized: NormalizedQuery,
    dosage: DosageExtractionResult,
    expansion: ExpansionResult,
) -> list[MatchedEmbargoRule]:
    """Match all versioned compliance rules across surface tokens, canonical generics, and aliases."""
    surface_lower = {tok.text.lower() for tok in normalized.tokens}
    residual_lower = {t.lower() for t in dosage.residual_terms}
    canonical_lower = {c.canonical_generic.lower() for c in expansion.candidates}
    expanded_lower = {t.lower() for t in expansion.all_expanded_terms}
    full_norm = normalized.normalized_text.lower()

    matched: list[MatchedEmbargoRule] = []
    seen_keys: set[tuple[str, str]] = set()

    for rule in rules:
        term_key = rule.term.strip().lower()
        if not term_key:
            continue
        matched_via = ""
        specificity = 0

        if term_key in canonical_lower:
            matched_via = "canonical_generic"
            specificity = 40 + len(term_key)
        elif term_key in surface_lower or term_key in residual_lower:
            matched_via = "surface_exact"
            specificity = 35 + len(term_key)
        elif term_key in expanded_lower:
            matched_via = "synonym_expansion"
            specificity = 30 + len(term_key)
        elif len(term_key) >= 2 and term_key in full_norm:
            matched_via = "normalized_substring"
            specificity = 20 + len(term_key)

        if matched_via:
            dedup = (rule.rule_id, term_key)
            if dedup not in seen_keys:
                seen_keys.add(dedup)
                matched.append(
                    MatchedEmbargoRule(
                        rule_id=rule.rule_id,
                        term=rule.term,
                        matched_via=matched_via,
                        action=_parse_action(rule.action),
                        risk_category=rule.risk_category,
                        priority=rule.priority,
                        specificity=specificity,
                        notice_code=rule.notice_code,
                        reason=rule.reason,
                    )
                )

    # Also inspect canonical groups' otc_class metadata so controlled classes cannot bypass via omitted rules.
    for cand in expansion.candidates:
        implicit = OTC_CLASS_IMPLICIT_ACTION.get(cand.otc_class.upper())
        if implicit is None:
            continue
        action, risk_cat, prio, notice_code, reason = implicit
        rule_id = f"IMPLICIT-{cand.otc_class.upper()}-{cand.group_id}"
        dedup = (rule_id, cand.canonical_generic.lower())
        if dedup not in seen_keys:
            seen_keys.add(dedup)
            matched.append(
                MatchedEmbargoRule(
                    rule_id=rule_id,
                    term=cand.canonical_generic,
                    matched_via="group_otc_class",
                    action=action,
                    risk_category=risk_cat,
                    priority=prio,
                    specificity=25 + len(cand.canonical_generic),
                    notice_code=notice_code,
                    reason=reason,
                )
            )

    return matched


def resolve_winning_rule(
    matched_rules: list[MatchedEmbargoRule],
    policy: CompliancePolicy,
) -> tuple[MatchedEmbargoRule | None, tuple[MatchedEmbargoRule, ...]]:
    """Order matched rules strictly by (action_severity, priority, specificity, rule_id) (TRAP-19).

    Ensures high-severity contraband or Rx rules always override permissive OTC rules
    regardless of token position in the query or rule registration order.
    """
    if not matched_rules:
        return None, ()

    def _rank_key(rule: MatchedEmbargoRule) -> tuple[int, int, int, str]:
        action_weight = policy.action_priority.get(rule.action.value, 0)
        return (-action_weight, -rule.priority, -rule.specificity, rule.rule_id)

    ordered = tuple(sorted(matched_rules, key=_rank_key))
    return ordered[0], ordered


def calibrate_query_confidence(
    normalized: NormalizedQuery,
    dosage: DosageExtractionResult,
    expansion: ExpansionResult,
    matched_rules: tuple[MatchedEmbargoRule, ...],
    policy: CompliancePolicy,
) -> ConfidenceCalibration:
    """Compute temperature-scaled domain confidence and OOD rejection flag (TRAP-44)."""
    temp = max(policy.calibration_temperature, 0.1)
    coverage = expansion.matched_ratio if dosage.residual_terms else 0.0
    symbol_ratio = normalized.symbol_ratio
    chem_codes = sum(1 for tok in normalized.tokens if tok.kind == TokenKind.CHEMICAL_CODE)
    anomalous_dosages = sum(1 for spec in dosage.specs if spec.is_anomalous)

    # Construct linear domain log-odds from interpretable pharma retrieval features.
    raw_logit = -1.35
    raw_logit += 3.10 * coverage
    if expansion.candidates:
        raw_logit += 0.65
    if matched_rules:
        raw_logit += 0.55
    if dosage.specs and expansion.candidates and anomalous_dosages == 0:
        raw_logit += 0.40
    if dosage.formulations and expansion.candidates:
        raw_logit += 0.25

    # Penalize OOD indicators: unrecognized hyphenated chemical codes, symbol floods, empty query.
    raw_logit -= 1.25 * chem_codes
    raw_logit -= 2.20 * symbol_ratio
    raw_logit -= 0.70 * anomalous_dosages
    if not normalized.tokens:
        raw_logit -= 2.50

    scaled = raw_logit / temp
    # Numerically stable sigmoid.
    if scaled >= 0:
        prob = 1.0 / (1.0 + math.exp(-scaled))
    else:
        exp_v = math.exp(scaled)
        prob = exp_v / (1.0 + exp_v)

    ood_reasons: list[str] = []
    if not normalized.tokens:
        ood_reasons.append("empty_normalized_query")
    if coverage < policy.ood_coverage_floor and not matched_rules:
        ood_reasons.append(f"low_lexical_coverage:{coverage:.2f}")
    if chem_codes > 0 and not expansion.candidates:
        ood_reasons.append(f"unrecognized_chemical_code:{chem_codes}")
    if symbol_ratio > policy.max_symbol_ratio:
        ood_reasons.append(f"excessive_symbol_noise:{symbol_ratio:.2f}")
    if prob < policy.ood_confidence_threshold and not matched_rules:
        ood_reasons.append(f"below_confidence_threshold:{prob:.2f}")

    # Hard compliance matches (contraband/Rx/known OTC rules) are in-distribution and handled by rules.
    has_blocking_or_rx_rule = any(
        r.action in (ComplianceAction.BLOCK_CONTRABAND, ComplianceAction.REQUIRE_RX_VERIFY)
        for r in matched_rules
    )
    is_ood = bool(ood_reasons) and not has_blocking_or_rx_rule and not expansion.candidates

    return ConfidenceCalibration(
        raw_logit=raw_logit,
        temperature=temp,
        calibrated_confidence=prob,
        lexical_coverage=coverage,
        symbol_ratio=symbol_ratio,
        unknown_chemical_codes=chem_codes,
        is_ood_rejected=is_ood,
        ood_reasons=tuple(ood_reasons),
    )


def evaluate_compliance(
    *,
    resolution: CanaryResolution,
    normalized: NormalizedQuery,
    dosage: DosageExtractionResult,
    expansion: ExpansionResult,
    policy: CompliancePolicy,
) -> ComplianceVerdict:
    """Run full compliance evaluation combining rule priority resolution and OOD gating."""
    raw_matches = _collect_rule_matches(
        resolution.payload.compliance_rules,
        normalized,
        dosage,
        expansion,
    )
    winning_rule, ordered_rules = resolve_winning_rule(raw_matches, policy)
    calibration = calibrate_query_confidence(normalized, dosage, expansion, ordered_rules, policy)

    # Channel restriction check: parenteral injections are restricted on mini_program channel unless already blocked.
    if winning_rule is not None and winning_rule.action == ComplianceAction.BLOCK_CONTRABAND:
        action = ComplianceAction.BLOCK_CONTRABAND
        risk_cat = winning_rule.risk_category
    elif winning_rule is not None and winning_rule.action == ComplianceAction.REQUIRE_RX_VERIFY:
        action = ComplianceAction.REQUIRE_RX_VERIFY
        risk_cat = winning_rule.risk_category
    elif calibration.is_ood_rejected:
        action = ComplianceAction.DEFER_OOD_REVIEW
        risk_cat = RiskCategory.OOD_UNRECOGNIZED.value
    elif winning_rule is not None:
        action = winning_rule.action
        risk_cat = winning_rule.risk_category
    elif dosage.route_hint == "parenteral_injection":
        action = ComplianceAction.REQUIRE_RX_VERIFY
        risk_cat = RiskCategory.PRESCRIPTION_ONLY.value
    else:
        action = ComplianceAction.ALLOW_OTC
        risk_cat = RiskCategory.OTC_GENERAL.value

    block_notice: BlockNotice | None = None
    if action == ComplianceAction.BLOCK_CONTRABAND and winning_rule is not None:
        digest = hashlib.sha256(
            f"{resolution.version_id}:{winning_rule.rule_id}:{normalized.normalized_text}".encode("utf-8")
        ).hexdigest()[:12]
        block_notice = BlockNotice(
            notice_id=f"BLK-{digest.upper()}",
            notice_code=winning_rule.notice_code,
            blocking_rule_id=winning_rule.rule_id,
            matched_term=winning_rule.term,
            risk_category=winning_rule.risk_category,
            reason=winning_rule.reason,
            lexicon_version_id=resolution.version_id,
            lexicon_fingerprint=resolution.fingerprint,
        )

    return ComplianceVerdict(
        action=action,
        is_blocked=(action == ComplianceAction.BLOCK_CONTRABAND),
        requires_rx_verification=(action == ComplianceAction.REQUIRE_RX_VERIFY),
        risk_category=risk_cat,
        winning_rule=winning_rule,
        matched_rules=ordered_rules,
        calibration=calibration,
        block_notice=block_notice,
        lexicon_version_id=resolution.version_id,
        lexicon_fingerprint=resolution.fingerprint,
    )
