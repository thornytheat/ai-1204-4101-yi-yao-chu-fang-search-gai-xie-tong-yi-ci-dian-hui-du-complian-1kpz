"""Service facade for compiling guarded pharmaceutical query rewrite trees."""

from __future__ import annotations

from typing import Any

from rx_synonym_router.dosage_extractor.contracts import DosageExtractionResult
from rx_synonym_router.generic_expander.contracts import ExpansionResult
from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery
from rx_synonym_router.rx_compliance_gate.contracts import ComplianceVerdict

from .beam_rewriter import compile_rewrite_tree, format_query_dsl
from .contracts import BeamGuardConfig, QueryRewriteTree


class QueryTreeBuilderService:
    """Public service building Boolean/Boosted query ASTs with beam repetition guards."""

    def __init__(self, config: BeamGuardConfig | None = None) -> None:
        self.config = config or BeamGuardConfig()

    def build_tree(
        self,
        *,
        normalized: NormalizedQuery,
        dosage: DosageExtractionResult,
        expansion: ExpansionResult,
        verdict: ComplianceVerdict,
    ) -> QueryRewriteTree:
        """Compile a version-constrained, beam-guarded query AST."""
        return compile_rewrite_tree(
            normalized=normalized,
            dosage=dosage,
            expansion=expansion,
            verdict=verdict,
            config=self.config,
        )

    def render_dsl(self, tree: QueryRewriteTree) -> str:
        """Re-render a canonical DSL expression from a QueryRewriteTree."""
        return format_query_dsl(
            tree.must_clauses,
            tree.should_clauses,
            tree.filter_clauses,
            tree.must_not_clauses,
            tree.status,
        )

    def estimate_recall_fanout(self, tree: QueryRewriteTree) -> dict[str, Any]:
        """Estimate retrieval fanout and guard activity metrics for search diagnostics."""
        must_count = len(tree.must_clauses)
        should_count = len(tree.should_clauses)
        filter_count = len(tree.filter_clauses)
        fanout_factor = 0.0
        if tree.status != "BLOCKED_EMPTY":
            fanout_factor = round(1.0 + 0.35 * should_count + 0.15 * len(tree.beam_paths), 3)
        return {
            "status": tree.status,
            "must_clauses": must_count,
            "should_clauses": should_count,
            "filter_clauses": filter_count,
            "total_expanded_terms": tree.total_expanded_terms,
            "estimated_fanout_factor": fanout_factor,
            "truncated_by_guard": tree.truncated_by_guard,
            "repeat_guard_triggers": tree.repeat_guard_triggers,
        }
