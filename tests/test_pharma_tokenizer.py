"""Unit tests for M1 pharma_tokenizer (including TRAP-45 Unicode NFKC offset preservation)."""

from __future__ import annotations

import unittest

from rx_synonym_router.core import QueryValidationError
from rx_synonym_router.pharma_tokenizer import (
    PharmaTokenizerService,
    TokenKind,
    TokenizerPolicy,
)


class TestPharmaTokenizer(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = PharmaTokenizerService()

    def test_nfkc_ligature_and_fullwidth_offset_alignment_trap45(self) -> None:
        """TRAP-45: Full-width digits, ㎎ ligature expansion, zero-width & emoji preserve exact raw offsets."""
        raw = "芬必得\u3000３００㎎\u200b缓释胶囊💊"
        res = self.svc.tokenize(raw)

        self.assertTrue(self.svc.verify_span_integrity(res))
        self.assertEqual(res.dropped_zero_width_count, 1)
        self.assertGreaterEqual(res.dropped_symbol_count, 1)

        by_text = {tok.text: tok for tok in res.tokens}
        self.assertIn("芬必得", by_text)
        self.assertIn("300mg", by_text)
        self.assertIn("缓释胶囊", by_text)

        dosage_tok = by_text["300mg"]
        self.assertEqual(raw[dosage_tok.orig_start : dosage_tok.orig_end], "３００㎎")
        self.assertEqual(dosage_tok.kind, TokenKind.NUMERIC_DOSAGE)

        form_tok = by_text["缓释胶囊"]
        self.assertEqual(raw[form_tok.orig_start : form_tok.orig_end], "缓释胶囊")

    def test_combining_diacritic_folding_offset_alignment_trap45(self) -> None:
        """TRAP-45: Combining accents (e + U+0301) fold cleanly while slicing original grapheme cluster."""
        raw = "Ibuprofe\u0301n 200mg/5ml 混悬滴剂"
        res = self.svc.tokenize(raw)

        self.assertTrue(self.svc.verify_span_integrity(res))
        self.assertGreaterEqual(res.combining_folded_count, 1)
        self.assertEqual(res.tokens[0].text, "ibuprofen")
        self.assertEqual(self.svc.slice_original(res, res.tokens[0]), "Ibuprofe\u0301n")
        self.assertEqual(res.tokens[1].text, "200mg/5ml")

    def test_mixed_cjk_latin_dosage_unspaced_segmentation(self) -> None:
        """Unspaced mixed Chinese drug query splits into brand, generic, formulation, and dosage."""
        raw = "芬必得布洛芬缓释胶囊300mg"
        res = self.svc.tokenize(raw)

        self.assertEqual(res.token_texts, ("芬必得", "布洛芬", "缓释胶囊", "300mg"))
        self.assertTrue(self.svc.verify_span_integrity(res))

    def test_chemical_code_hyphen_preservation(self) -> None:
        """Hyphenated alphanumeric codes are preserved as CHEMICAL_CODE tokens for OOD detection."""
        raw = "xq9z-8841-alpha-flux-000 !!!"
        res = self.svc.tokenize(raw)

        self.assertEqual(len(res.tokens), 1)
        self.assertEqual(res.tokens[0].kind, TokenKind.CHEMICAL_CODE)
        self.assertEqual(res.tokens[0].text, "xq9z-8841-alpha-flux-000")
        self.assertGreater(res.symbol_ratio, 0.1)

    def test_highlight_projection_onto_original_offsets(self) -> None:
        """Matched normalized terms map back to raw full-width/diacritic slices for UI/API highlighting."""
        raw = "美林　Ibuprofe\u0301n １００㎎"
        res = self.svc.tokenize(raw)
        spans = self.svc.build_highlight_spans(res, {"美林", "ibuprofen"})

        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[0]["raw_excerpt"], "美林")
        self.assertEqual(spans[1]["raw_excerpt"], "Ibuprofe\u0301n")

    def test_query_length_limit_and_custom_vocab_registration(self) -> None:
        """Excessively long queries raise QueryValidationError; dynamic vocab splits custom CJK names."""
        strict_svc = PharmaTokenizerService(policy=TokenizerPolicy(max_query_chars=16))
        with self.assertRaises(QueryValidationError):
            strict_svc.tokenize("布洛芬" * 10)

        added = self.svc.register_vocab_terms(["奥司他韦", "达菲"])
        self.assertEqual(added, 2)
        res = self.svc.tokenize("达菲奥司他韦胶囊75mg")
        self.assertEqual(res.token_texts[:3], ("达菲", "奥司他韦", "胶囊"))


if __name__ == "__main__":
    unittest.main()
