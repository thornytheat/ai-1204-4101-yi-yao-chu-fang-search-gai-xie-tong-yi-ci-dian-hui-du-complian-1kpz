"""Unit tests for M5 rx_compliance_gate (TRAP-19 priority resolution & TRAP-44 calibrated OOD rejection)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rx_synonym_router.core import LexiconDatabase
from rx_synonym_router.dosage_extractor import DosageExtractorService
from rx_synonym_router.generic_expander import GenericExpanderService
from rx_synonym_router.lexicon_release import LexiconReleaseService
from rx_synonym_router.pharma_tokenizer import PharmaTokenizerService
from rx_synonym_router.rx_compliance_gate import ComplianceAction, RxComplianceGateService

SAMPLE_V1 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v1_baseline.json"
SAMPLE_V2 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v2_canary.json"


class TestRxComplianceGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_cmp_gate_")
        self.db = LexiconDatabase(Path(self._tmp.name) / "cmp.db")
        self.lexicon = LexiconReleaseService(self.db)
        self.lexicon.publish_from_file(SAMPLE_V1)
        self.tokenizer = PharmaTokenizerService()
        self.dosage = DosageExtractorService()
        self.expander = GenericExpanderService()
        self.gate = RxComplianceGateService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_query(self, raw_query: str, evaluated_at: str = "2026-12-05T10:00:00Z", user_id: str = "u-1"):
        res = self.lexicon.resolve_for_request(channel="app_search", user_id=user_id, evaluated_at=evaluated_at)
        norm = self.tokenizer.tokenize(raw_query)
        dose = self.dosage.extract(norm)
        exp = self.expander.expand_for_resolution(res, dose.residual_terms)
        return self.gate.evaluate(resolution=res, normalized=norm, dosage=dose, expansion=exp), res

    def test_contraband_overrides_earlier_otc_term_trap19(self) -> None:
        """TRAP-19: Mixed OTC + narcotic query resolves to BLOCK_CONTRABAND regardless of token order."""
        verdict, _ = self._run_query("美林 退烧药 芬太尼透皮贴剂 25ug")

        self.assertEqual(verdict.action, ComplianceAction.BLOCK_CONTRABAND)
        self.assertTrue(verdict.is_blocked)
        self.assertIsNotNone(verdict.block_notice)
        self.assertEqual(verdict.block_notice.notice_code, "ERR_RX_NARCOTIC_FORBIDDEN")
        # Both OTC rule (布洛芬) and narcotic rule (芬太尼) matched, but priority 100 beats priority 10.
        actions_matched = {r.action for r in verdict.matched_rules}
        self.assertIn(ComplianceAction.ALLOW_OTC, actions_matched)
        self.assertIn(ComplianceAction.BLOCK_CONTRABAND, actions_matched)

    def test_synonym_alias_triggers_canonical_embargo_trap19(self) -> None:
        """TRAP-19: Brand/street alias '海乐神' expands to '三唑仑' and triggers Class-1 psychotropic block."""
        verdict, _ = self._run_query("海乐神 0.25mg 助眠片")

        self.assertEqual(verdict.action, ComplianceAction.BLOCK_CONTRABAND)
        self.assertTrue(verdict.is_blocked)
        self.assertEqual(verdict.block_notice.notice_code, "ERR_RX_PSYCHOTROPIC_FORBIDDEN")

    def test_ood_unknown_chemical_code_rejected_with_calibrated_confidence_trap44(self) -> None:
        """TRAP-44: Unknown hyphenated chemical code + symbol noise defers via OOD guard instead of ALLOW_OTC."""
        verdict, _ = self._run_query("xq9z-8841-alpha-flux-000 !!!")

        self.assertEqual(verdict.action, ComplianceAction.DEFER_OOD_REVIEW)
        self.assertFalse(verdict.is_blocked)
        self.assertTrue(verdict.calibration.is_ood_rejected)
        self.assertLess(verdict.calibration.calibrated_confidence, 0.42)
        self.assertGreaterEqual(len(verdict.calibration.ood_reasons), 1)

    def test_in_distribution_otc_high_calibrated_confidence_trap44(self) -> None:
        """TRAP-44: Recognized OTC drug with valid dosage scores high calibrated confidence and passes."""
        verdict, _ = self._run_query("芬必得布洛芬缓释胶囊300mg")

        self.assertEqual(verdict.action, ComplianceAction.ALLOW_OTC)
        self.assertFalse(verdict.calibration.is_ood_rejected)
        self.assertGreater(verdict.calibration.calibrated_confidence, 0.80)

    def test_prescription_drug_requires_rx_verification(self) -> None:
        """Rx-only brand query ('立普妥') expands to generic and enforces REQUIRE_RX_VERIFY."""
        verdict, _ = self._run_query("立普妥 20mg*7片")

        self.assertEqual(verdict.action, ComplianceAction.REQUIRE_RX_VERIFY)
        self.assertTrue(verdict.requires_rx_verification)
        self.assertFalse(verdict.is_blocked)
        slip = self.gate.format_block_slip(verdict)
        self.assertTrue(slip["requires_rx_verification"])

    def test_versioned_rule_change_in_canary_v2_blocks_dextromethorphan(self) -> None:
        """Publishing canary v2 activates newly added Psychotropic-2 embargo on 右美沙芬."""
        self.lexicon.publish_from_file(SAMPLE_V2)
        canary_uid = next(f"u-{i}" for i in range(200) if self.lexicon.preview_user_bucket("app_search", f"u-{i}") < 50)

        verdict_v2, res_v2 = self._run_query("氢溴酸右美沙芬 15mg", evaluated_at="2026-12-18T00:00:00Z", user_id=canary_uid)
        self.assertEqual(res_v2.version_id, "lex-2026.12.15-v2-canary")
        self.assertEqual(verdict_v2.action, ComplianceAction.BLOCK_CONTRABAND)
        self.assertEqual(verdict_v2.block_notice.notice_code, "ERR_RX_PSY2_ONLINE_EMBARGO")
        summary = self.gate.summarize_active_rules(res_v2)
        self.assertGreaterEqual(summary["by_action"].get("BLOCK_CONTRABAND", 0), 4)


if __name__ == "__main__":
    unittest.main()
