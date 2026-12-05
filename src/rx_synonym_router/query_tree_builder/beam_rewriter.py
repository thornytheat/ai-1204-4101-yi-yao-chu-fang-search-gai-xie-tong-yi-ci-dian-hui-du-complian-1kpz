"""Beam-guarded rewrite path search (TRAP-49) and Boolean/Boosted query AST compilation."""

from __future__ import annotations

from dataclasses import dataclass

from rx_synonym_router.dosage_extractor.contracts import DosageExtractionResult
from rx_synonym_router.generic_expander.contracts import ExpansionCandidate, ExpansionResult
from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery
from rx_synonym_router.rx_compliance_gate.contracts import ComplianceAction, ComplianceVerdict

from .contracts import (
    BeamGuardConfig,
    QueryClause,
    QueryNodeType,
    QueryRewriteTree,
    RewritePath,
)


@dataclass(frozen=True)
class _ConceptSlot:
    """Deduplicated drug concept slot feeding beam expansion."""

    slot_id: str
    options: tuple[tuple[str, float], ...]  # (term, base_score)


def _has_ngram_repeat(sequence: tuple[str, ...], candidate: str, ngram_size: int) -> bool:
    """Detect repeated unigrams or repeated n-gram loops in a beam hypothesis (TRAP-49)."""
    cand_low = candidate.lower()
    seq_low = tuple(t.lower() for t in sequence)
    if cand_low in seq_low:
        return True
    if ngram_size >= 2 and len(seq_low) >= ngram_size:
        extended = seq_low + (cand_low,)
        tail = extended[-ngram_size:]
        for idx in range(len(extended) - ngram_size):
            if extended[idx : idx + ngram_size] == tail:
                return True
    return False


def _build_concept_slots(
    expansion: ExpansionResult,
    dosage: DosageExtractionResult,
    config: BeamGuardConfig,
) -> tuple[list[_ConceptSlot], int]:
    """Collapse duplicate synonym mentions into unique concept slots, counting dropped repeats."""
    slots: list[_ConceptSlot] = []
    seen_groups: set[str] = set()
    seen_terms: set[str] = set()
    repeat_drops = 0

    for cand in expansion.candidates:
        if cand.group_id in seen_groups:
            repeat_drops += 1
            continue
        seen_groups.add(cand.group_id)
        options: list[tuple[str, float]] = [(cand.canonical_generic, 1.0)]
        seen_terms.add(cand.canonical_generic.lower())
        for rank, alias in enumerate(cand.aliases):
            alias_low = alias.lower()
            if alias_low in seen_terms:
                repeat_drops += 1
                continue
            seen_terms.add(alias_low)
            decay = max(0.55, 0.90 - 0.06 * rank)
            options.append((alias, decay))
        slots.append(_ConceptSlot(slot_id=cand.group_id, options=tuple(options[: config.beam_width])))

    for unknown in expansion.unknown_terms:
        low = unknown.lower()
        if low in seen_terms:
            repeat_drops += 1
            continue
        seen_terms.add(low)
        # Keep non-empty unknown terms (e.g. symptom hints like "退烧药") with moderate weight.
        if len(unknown) >= 2:
            slots.append(_ConceptSlot(slot_id=f"unk:{low}", options=((unknown, 0.65),)))

    # Append primary dosage canonical key as a constrained beam slot if non-anomalous.
    for spec in dosage.specs:
        if not spec.is_anomalous:
            key = spec.canonical_key
            if key.lower() not in seen_terms:
                seen_terms.add(key.lower())
                slots.append(_ConceptSlot(slot_id=f"dose:{key}", options=((key, 0.85),)))
            else:
                repeat_drops += 1

    return slots, repeat_drops


def run_guarded_beam_search(
    slots: list[_ConceptSlot],
    config: BeamGuardConfig,
    initial_repeat_drops: int = 0,
) -> tuple[tuple[RewritePath, ...], bool, int]:
    """Generate top-k rewrite paths with length cap, repeat guard, and score pruning (TRAP-49)."""
    if not slots:
        return (), False, initial_repeat_drops

    truncated = False
    active_slots = slots
    if len(slots) > config.max_clause_length:
        active_slots = slots[: config.max_clause_length]
        truncated = True

    beam: list[RewritePath] = [
        RewritePath(terms=(), score=1.0, repeat_penalties_applied=0, pruned_duplicates=initial_repeat_drops)
    ]
    repeat_triggers = initial_repeat_drops

    for slot in active_slots:
        next_beam: list[RewritePath] = []
        seen_path_keys: set[tuple[str, ...]] = set()
        for hyp in beam:
            if len(hyp.terms) >= config.max_clause_length:
                truncated = True
                next_beam.append(hyp)
                continue

            for term, base_score in slot.options:
                if _has_ngram_repeat(hyp.terms, term, config.max_repeat_ngram):
                    repeat_triggers += 1
                    penalized_score = hyp.score * config.repeat_penalty
                    # Prune duplicate loop branches rather than emitting repeated terms.
                    if penalized_score >= config.min_branch_score:
                        continue
                    continue

                new_terms = hyp.terms + (term,)
                norm_key = tuple(t.lower() for t in new_terms)
                if norm_key in seen_path_keys:
                    repeat_triggers += 1
                    continue
                seen_path_keys.add(norm_key)

                # Length-normalized geometric step score keeps paths comparable.
                new_score = (hyp.score * len(hyp.terms) + base_score) / (len(hyp.terms) + 1)
                if new_score < config.min_branch_score:
                    continue
                next_beam.append(
                    RewritePath(
                        terms=new_terms,
                        score=new_score,
                        repeat_penalties_applied=hyp.repeat_penalties_applied,
                        pruned_duplicates=hyp.pruned_duplicates,
                    )
                )

        if not next_beam:
            break
        next_beam.sort(key=lambda p: (-round(p.score, 6), len(p.terms), p.terms))
        beam = next_beam[: config.beam_width]

    return tuple(beam), truncated, repeat_triggers


def format_query_dsl(
    must: tuple[QueryClause, ...],
    should: tuple[QueryClause, ...],
    filters: tuple[QueryClause, ...],
    must_not: tuple[QueryClause, ...],
    status: str,
) -> str:
    """Compile AST clause lists into a deterministic Boolean/Boosted query DSL string."""
    if status == "BLOCKED_EMPTY":
        block_terms = " AND ".join(f"NOT {c.field}:{c.value}" for c in must_not)
        return f"BLOCKED({block_terms})" if block_terms else "BLOCKED()"

    parts: list[str] = []
    if must:
        must_expr = " AND ".join(f"{c.field}:\"{c.value}\"^{c.boost:.2f}" for c in must)
        parts.append(f"MUST({must_expr})")
    if should:
        should_expr = " OR ".join(f"{c.field}:\"{c.value}\"^{c.boost:.2f}" for c in should)
        parts.append(f"SHOULD({should_expr})")
    if filters:
        filter_expr = " AND ".join(f"{c.field}={c.value}" for c in filters)
        parts.append(f"FILTER({filter_expr})")
    if must_not:
        not_expr = " AND ".join(f"{c.field}:{c.value}" for c in must_not)
        parts.append(f"MUST_NOT({not_expr})")
    return " ".join(parts) if parts else "EMPTY()"


def compile_rewrite_tree(
    *,
    normalized: NormalizedQuery,
    dosage: DosageExtractionResult,
    expansion: ExpansionResult,
    verdict: ComplianceVerdict,
    config: BeamGuardConfig,
) -> QueryRewriteTree:
    """Build the final version-bound query AST governed by compliance verdict and beam guards."""
    if verdict.action == ComplianceAction.BLOCK_CONTRABAND:
        blocked_term = verdict.block_notice.matched_term if verdict.block_notice else normalized.normalized_text
        must_not = (
            QueryClause(
                node_type=QueryNodeType.MUST_NOT,
                field="drug.contraband",
                value=blocked_term,
                boost=0.0,
                source="compliance_embargo",
            ),
        )
        dsl = format_query_dsl((), (), (), must_not, "BLOCKED_EMPTY")
        return QueryRewriteTree(
            status="BLOCKED_EMPTY",
            lexicon_version_id=verdict.lexicon_version_id,
            lexicon_fingerprint=verdict.lexicon_fingerprint,
            must_clauses=(),
            should_clauses=(),
            filter_clauses=(),
            must_not_clauses=must_not,
            beam_paths=(),
            dsl=dsl,
            total_expanded_terms=0,
            truncated_by_guard=False,
            repeat_guard_triggers=0,
            metadata={"block_notice_code": verdict.block_notice.notice_code if verdict.block_notice else ""},
        )

    if verdict.action == ComplianceAction.DEFER_OOD_REVIEW:
        raw_clauses = tuple(
            QueryClause(
                node_type=QueryNodeType.SHOULD,
                field="raw.surface",
                value=tok.text,
                boost=1.0,
                source="ood_unexpanded",
            )
            for tok in normalized.tokens[: config.max_clause_length]
        )
        filters = (
            QueryClause(
                node_type=QueryNodeType.FILTER,
                field="routing.ood_review",
                value="true",
                boost=1.0,
                source="compliance_ood",
            ),
        )
        dsl = format_query_dsl((), raw_clauses, filters, (), "DEFERRED_OOD")
        return QueryRewriteTree(
            status="DEFERRED_OOD",
            lexicon_version_id=verdict.lexicon_version_id,
            lexicon_fingerprint=verdict.lexicon_fingerprint,
            must_clauses=(),
            should_clauses=raw_clauses,
            filter_clauses=filters,
            must_not_clauses=(),
            beam_paths=(),
            dsl=dsl,
            total_expanded_terms=len(raw_clauses),
            truncated_by_guard=len(normalized.tokens) > config.max_clause_length,
            repeat_guard_triggers=0,
            metadata={"ood_reasons": list(verdict.calibration.ood_reasons)},
        )

    slots, initial_drops = _build_concept_slots(expansion, dosage, config)
    beam_paths, truncated, repeat_triggers = run_guarded_beam_search(slots, config, initial_drops)

    must_list: list[QueryClause] = []
    should_list: list[QueryClause] = []
    filter_list: list[QueryClause] = []
    seen_canonical: set[str] = set()
    seen_should: set[str] = set()
    budget = config.max_expanded_terms

    # Populate MUST clauses with deduplicated canonical generic drug names.
    for cand in expansion.candidates:
        if cand.canonical_generic in seen_canonical:
            continue
        if len(must_list) >= config.max_clause_length or budget <= 0:
            truncated = True
            break
        seen_canonical.add(cand.canonical_generic)
        must_list.append(
            QueryClause(
                node_type=QueryNodeType.MUST,
                field="drug.generic_name",
                value=cand.canonical_generic,
                boost=config.boost_canonical,
                source=f"canonical:{cand.group_id}",
            )
        )
        budget -= 1

    # Populate SHOULD clauses with bounded aliases from surviving beam paths and candidates.
    for cand in expansion.candidates:
        for alias in cand.aliases:
            if alias in seen_canonical or alias in seen_should:
                continue
            if budget <= 0:
                truncated = True
                break
            seen_should.add(alias)
            should_list.append(
                QueryClause(
                    node_type=QueryNodeType.SHOULD,
                    field="drug.synonym",
                    value=alias,
                    boost=config.boost_alias,
                    source=f"alias:{cand.group_id}",
                )
            )
            budget -= 1

    for unknown in expansion.unknown_terms:
        if unknown in seen_canonical or unknown in seen_should or len(unknown) < 2:
            continue
        if budget <= 0:
            truncated = True
            break
        seen_should.add(unknown)
        should_list.append(
            QueryClause(
                node_type=QueryNodeType.SHOULD,
                field="drug.surface_hint",
                value=unknown,
                boost=0.85,
                source="residual_term",
            )
        )
        budget -= 1

    # Compile dosage, formulation, and Rx/OTC compliance filters.
    for spec in dosage.specs:
        if not spec.is_anomalous:
            filter_list.append(
                QueryClause(
                    node_type=QueryNodeType.FILTER,
                    field=f"dosage.{spec.unit.value}",
                    value=spec.canonical_key,
                    boost=config.boost_dosage,
                    source="dosage_extractor",
                )
            )
    for form in dosage.formulations:
        filter_list.append(
            QueryClause(
                node_type=QueryNodeType.FILTER,
                field="formulation.class",
                value=form.value,
                boost=1.0,
                source="dosage_extractor",
            )
        )
    if verdict.action == ComplianceAction.REQUIRE_RX_VERIFY:
        filter_list.append(
            QueryClause(
                node_type=QueryNodeType.FILTER,
                field="compliance.rx_verify_required",
                value="true",
                boost=1.0,
                source="compliance_gate",
            )
        )
    else:
        filter_list.append(
            QueryClause(
                node_type=QueryNodeType.FILTER,
                field="compliance.otc_channel_eligible",
                value="true",
                boost=1.0,
                source="compliance_gate",
            )
        )

    must_t = tuple(must_list)
    should_t = tuple(should_list)
    filter_t = tuple(filter_list)
    status = "REWRITTEN_RX" if verdict.requires_rx_verification else "REWRITTEN_OTC"
    dsl = format_query_dsl(must_t, should_t, filter_t, (), status)

    return QueryRewriteTree(
        status=status,
        lexicon_version_id=verdict.lexicon_version_id,
        lexicon_fingerprint=verdict.lexicon_fingerprint,
        must_clauses=must_t,
        should_clauses=should_t,
        filter_clauses=filter_t,
        must_not_clauses=(),
        beam_paths=beam_paths,
        dsl=dsl,
        total_expanded_terms=len(must_t) + len(should_t),
        truncated_by_guard=truncated,
        repeat_guard_triggers=repeat_triggers,
        metadata={
            "route_hint": dosage.route_hint,
            "beam_count": len(beam_paths),
        },
    )
