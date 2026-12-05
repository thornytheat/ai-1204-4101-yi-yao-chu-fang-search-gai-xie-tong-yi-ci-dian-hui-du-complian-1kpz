"""Unit tests for M2 dosage_extractor."""

from __future__ import annotations

import unittest

from rx_synonym_router.dosage_extractor import (
    DosageExtractorService,
    DosagePolicy,
    DosageSpec,
    DosageUnit,
    FormulationClass,
)
from rx_synonym_router.pharma_tokenizer import PharmaTokenizerService


class TestDosageExtractor(unittest.TestCase):
    def setUp(self) -> None:
        self.tokenizer = PharmaTokenizerService()
        self.extractor = DosageExtractorService()

    def test_unit_conversion_grams_micrograms_and_chinese_units(self) -> None:
        """Grams, micrograms, and Chinese 毫克 normalize into canonical milligram values."""
        q1 = self.tokenizer.tokenize("阿莫西林胶囊 0.25g")
        r1 = self.extractor.extract(q1)
        self.assertEqual(len(r1.specs), 1)
        self.assertEqual(r1.specs[0].value, 250.0)
        self.assertEqual(r1.specs[0].unit, DosageUnit.MILLIGRAM)

        q2 = self.tokenizer.tokenize("芬太尼透皮贴剂 25ug")
        r2 = self.extractor.extract(q2)
        self.assertAlmostEqual(r2.specs[0].value, 0.025, places=6)
        self.assertEqual(r2.route_hint, "transdermal")

        q3 = self.tokenizer.tokenize("拜唐苹 阿卡波糖片 50毫克")
        r3 = self.extractor.extract(q3)
        self.assertEqual(r3.specs[0].value, 50.0)
        self.assertIn(FormulationClass.TABLET, r3.formulations)

    def test_compound_ratio_concentration_parsing(self) -> None:
        """Compound liquid strengths like 100mg/5ml compute exact concentration ratios."""
        norm = self.tokenizer.tokenize("美林 ibuprofen 100mg/5ml 混悬滴剂")
        res = self.extractor.extract(norm)

        self.assertEqual(len(res.specs), 1)
        spec = res.specs[0]
        self.assertEqual(spec.value, 100.0)
        self.assertEqual(spec.denominator_value, 5.0)
        self.assertEqual(spec.denominator_unit, DosageUnit.MILLILITER)
        self.assertEqual(spec.concentration_ratio, 20.0)
        self.assertEqual(spec.canonical_key, "100mg/5ml")
        self.assertIn(FormulationClass.SUSPENSION_DROPS, res.formulations)
        self.assertEqual(res.route_hint, "oral_pediatric")

    def test_pack_count_and_residual_drug_filtering(self) -> None:
        """Pack notations like 20mg*7片 extract both strength and pack count without polluting drug terms."""
        norm = self.tokenizer.tokenize("立普妥 阿托伐他汀钙片 20mg*7片")
        res = self.extractor.extract(norm)

        self.assertEqual(res.specs[0].value, 20.0)
        self.assertEqual(res.specs[0].pack_count, 7)
        self.assertEqual(res.specs[0].pack_unit, "片")
        self.assertEqual(res.residual_terms, ("立普妥", "阿托伐他汀钙"))

    def test_anomalous_megadose_flagged_and_excluded_from_filters(self) -> None:
        """Implausibly large dosages exceeding policy limit are flagged anomalous and omitted from filters."""
        strict_ext = DosageExtractorService(policy=DosagePolicy(max_single_mg=5000.0))
        norm = self.tokenizer.tokenize("布洛芬 99999mg 缓释片")
        res = strict_ext.extract(norm)

        self.assertTrue(res.specs[0].is_anomalous)
        self.assertTrue(any("anomalous_dosage" in w for w in res.warnings))
        clauses = strict_ext.build_filter_clauses(res)
        self.assertFalse(any(c["field"].startswith("dosage.") for c in clauses))

    def test_dosage_compatibility_and_modified_release_conflict(self) -> None:
        """Dosage compatibility verifies strength & concentration; modified-release conflict guards safety."""
        req = DosageSpec(raw_text="100mg/5ml", value=100.0, unit=DosageUnit.MILLIGRAM, denominator_value=5.0, denominator_unit=DosageUnit.MILLILITER)
        same = DosageSpec(raw_text="100mg/5ml", value=100.5, unit=DosageUnit.MILLIGRAM, denominator_value=5.0, denominator_unit=DosageUnit.MILLILITER)
        diff = DosageSpec(raw_text="200mg/5ml", value=200.0, unit=DosageUnit.MILLIGRAM, denominator_value=5.0, denominator_unit=DosageUnit.MILLILITER)

        self.assertTrue(self.extractor.compare_dosage_compatibility(req, same))
        self.assertFalse(self.extractor.compare_dosage_compatibility(req, diff))
        self.assertTrue(
            self.extractor.is_modified_release_conflict(
                (FormulationClass.SUSTAINED_RELEASE_CAPSULE,),
                FormulationClass.CAPSULE,
            )
        )
        self.assertFalse(
            self.extractor.is_modified_release_conflict(
                (FormulationClass.SUSTAINED_RELEASE_CAPSULE,),
                FormulationClass.SUSTAINED_RELEASE_TABLET,
            )
        )

    def test_bare_number_followed_by_unit_token_merge(self) -> None:
        """Separated number and Chinese unit tokens combine into a single DosageSpec."""
        norm = self.tokenizer.tokenize("对乙酰氨基酚 500 毫克 混悬液")
        res = self.extractor.extract(norm)

        self.assertEqual(len(res.specs), 1)
        self.assertEqual(res.specs[0].value, 500.0)
        self.assertEqual(res.specs[0].unit, DosageUnit.MILLIGRAM)
        self.assertIn(FormulationClass.SUSPENSION, res.formulations)


if __name__ == "__main__":
    unittest.main()
