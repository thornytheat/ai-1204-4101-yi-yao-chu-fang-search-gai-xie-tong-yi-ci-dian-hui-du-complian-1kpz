"""Unit tests for M6 query_tree_builder (including TRAP-49 beam length & repeat guards)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rx_synonym_router.core import LexiconDatabase
from rx_synonym_router.dosage_extractor import DosageExtractorService
from rx_synonym_router.generic_expander import GenericExpanderService
from rx_synonym_router.lexicon_release import LexiconReleaseService
from rx_synonym_router.pharma_tokenizer import PharmaTokenizerService
from rx_synonym_router.query_tree_builder import BeamGuardConfig, QueryTreeBuilderService
from rx_synonym_router.rx_compliance_gate import RxComplianceGateService

SAMPLE_V1 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v1_baseline.json"


class TestQueryTreeBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_qtree_")
        self.db = LexiconDatabase(Path(self._tmp.name) / "qtree.db")
        self.lexicon = LexiconReleaseService(self.db)
        self.lexicon.publish_from_file(SAMPLE_V1)
        self.tokenizer = PharmaTokenizerService()
        self.dosage = DosageExtractorService()
        self.expander = GenericExpanderService()
        self.gate = RxComplianceGateService()
        self.builder = QueryTreeBuilderService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _compile(self, query: str, builder: QueryTreeBuilderService | None = None):
        res = self.lexicon.resolve_for_request(channel="app_search", user_id="u-1", evaluated_at="2026-12-05T10:00:00Z")
        norm = self.tokenizer.tokenize(query)
        dose = self.dosage.extract(norm)
        exp = self.expander.expand_for_resolution(res, dose.residual_terms)
        verd = self.gate.evaluate(resolution=res, normalized=norm, dosage=dose, expansion=exp)
        svc = builder or self.builder
        return svc.build_tree(normalized=norm, dosage=dose, expansion=exp, verdict=verd), svc

    def test_repeat_flood_pruned_without_duplicate_clauses_trap49(self) -> None:
        """TRAP-49: Repeated synonym flood collapses into unique canonical MUST/SHOULD clauses with guard triggers."""
        tree, _ = self._compile("Ibuprofe\u0301n 200mg/5ml 缓释 缓释 布洛芬 布洛芬 芬必得 美林")

        self.assertEqual(tree.status, "REWRITTEN_OTC")
        self.assertGreaterEqual(tree.repeat_guard_triggers, 3)
        must_values = [c.value for c in tree.must_clauses]
        should_values = [c.value for c in tree.should_clauses]
        self.assertEqual(must_values, ["布洛芬"])
        self.assertEqual(len(should_values), len(set(should_values)))
        for path in tree.beam_paths:
            low = [t.lower() for t in path.terms]
            self.assertEqual(len(low), len(set(low)))

    def test_hard_length_and_term_budget_caps_enforced_trap49(self) -> None:
        """TRAP-49: Strict BeamGuardConfig caps total expanded terms and marks truncated_by_guard."""
        tight = QueryTreeBuilderService(
            config=BeamGuardConfig(beam_width=2, max_expanded_terms=3, max_clause_length=2)
        )
        tree, _ = self._compile("芬必得 泰诺林 立普妥 拜唐苹 络活喜", builder=tight)

        self.assertLessEqual(tree.total_expanded_terms, 3)
        self.assertLessEqual(len(tree.must_clauses), 2)
        self.assertTrue(tree.truncated_by_guard)

    def test_blocked_contraband_emits_empty_safe_ast(self) -> None:
        """Blocked narcotic query emits BLOCKED_EMPTY AST with zero recall clauses and MUST_NOT guard."""
        tree, svc = self._compile("杜冷丁 哌替啶注射液 100mg")

        self.assertEqual(tree.status, "BLOCKED_EMPTY")
        self.assertEqual(tree.must_clauses, ())
        self.assertEqual(tree.should_clauses, ())
        self.assertEqual(len(tree.must_not_clauses), 1)
        self.assertTrue(tree.dsl.startswith("BLOCKED("))
        fanout = svc.estimate_recall_fanout(tree)
        self.assertEqual(fanout["estimated_fanout_factor"], 0.0)

    def test_ood_deferred_query_disables_synonym_expansion(self) -> None:
        """OOD rejected query outputs DEFERRED_OOD AST with unexpanded raw surface tokens only."""
        tree, _ = self._compile("xq9z-8841-alpha-flux-000 !!!")

        self.assertEqual(tree.status, "DEFERRED_OOD")
        self.assertEqual(tree.must_clauses, ())
        self.assertEqual(tree.beam_paths, ())
        self.assertTrue(any(f.field == "routing.ood_review" for f in tree.filter_clauses))

    def test_rx_query_attaches_rx_verify_and_dosage_filters(self) -> None:
        """Prescription query AST attaches compliance.rx_verify_required=true and dosage/formulation filters."""
        tree, svc = self._compile("立普妥 阿托伐他汀钙片 20mg*7片")

        self.assertEqual(tree.status, "REWRITTEN_RX")
        filter_fields = {f.field: f.value for f in tree.filter_clauses}
        self.assertEqual(filter_fields.get("compliance.rx_verify_required"), "true")
        self.assertEqual(filter_fields.get("dosage.mg"), "20mg*7")
        self.assertEqual(svc.render_dsl(tree), tree.dsl)

    def test_otc_query_fanout_metrics_and_version_binding(self) -> None:
        """Rewritten OTC AST binds exact lexicon_version_id/fingerprint and computes recall fanout."""
        tree, svc = self._compile("芬必得布洛芬缓释胶囊300mg")

        self.assertEqual(tree.lexicon_version_id, "lex-2026.12.01-v1")
        self.assertTrue(len(tree.lexicon_fingerprint) > 10)
        fanout = svc.estimate_recall_fanout(tree)
        self.assertGreater(fanout["estimated_fanout_factor"], 1.0)
        self.assertEqual(fanout["must_clauses"], 1)


if __name__ == "__main__":
    unittest.main()
