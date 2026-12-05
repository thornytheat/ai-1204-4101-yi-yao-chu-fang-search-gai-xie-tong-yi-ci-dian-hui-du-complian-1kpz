"""Unit tests for M4 generic_expander (TRAP-22 order-independent canonicalization & TRAP-54 cache invalidation)."""

from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path

from rx_synonym_router.core import LexiconDatabase
from rx_synonym_router.generic_expander import ExpanderPolicy, GenericExpanderService
from rx_synonym_router.lexicon_release import LexiconReleaseService, SynonymPairRecord


class TestGenericExpander(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_gen_exp_")
        self.db = LexiconDatabase(Path(self._tmp.name) / "exp.db")
        self.lexicon = LexiconReleaseService(self.db)
        self.expander = GenericExpanderService(policy=ExpanderPolicy(cache_capacity=64))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_order_and_direction_independent_equivalence_classes_trap22(self) -> None:
        """TRAP-22: All permutations and edge reversals yield identical group_id, canonical_generic, and members."""
        base_edges = [
            SynonymPairRecord("布洛芬", "芬必得", "M01AE01", "OTC_B"),
            SynonymPairRecord("芬必得", "美林", "M01AE01", "OTC_B"),
            SynonymPairRecord("ibuprofen", "布洛芬", "M01AE01", "OTC_B"),
        ]
        baseline = self.expander.canonicalize_pairs(base_edges)
        self.assertEqual(len(baseline), 1)
        self.assertEqual(baseline[0].canonical_generic, "布洛芬")

        # Check every permutation AND flipped edge orientations.
        for perm in itertools.permutations(base_edges):
            flipped = [
                SynonymPairRecord(e.right, e.left, e.atc_code, e.otc_class)
                for e in perm
            ]
            self.assertEqual(self.expander.canonicalize_pairs(perm), baseline)
            self.assertEqual(self.expander.canonicalize_pairs(flipped), baseline)

    def test_mixed_otc_severity_resolution_order_independent_trap22(self) -> None:
        """TRAP-22: Component otc_class resolves to highest regulatory risk regardless of edge order."""
        e1 = SynonymPairRecord("右美沙芬", "氢溴酸右美沙芬", "R05DA09", "OTC_A")
        e2 = SynonymPairRecord("右美沙芬", "止咳糖浆主药", "R05DA09", "PSYCHOTROPIC_2")

        g_forward = self.expander.canonicalize_pairs([e1, e2])
        g_reverse = self.expander.canonicalize_pairs([e2, e1])
        self.assertEqual(g_forward, g_reverse)
        self.assertEqual(g_forward[0].otc_class, "PSYCHOTROPIC_2")

    def test_fingerprint_cache_hit_and_invalidation_on_version_switch_trap54(self) -> None:
        """TRAP-54: Repeated queries hit cache; switching lexicon fingerprint evicts stale entries immediately."""
        self.lexicon.publish_from_dict(
            {
                "version_id": "v1",
                "channel": "app_search",
                "effective_from": "2026-12-01T00:00:00Z",
                "effective_to": "2026-12-10T00:00:00Z",
                "bucket_start": 0,
                "bucket_end": 100,
                "synonym_pairs": [
                    {"left": "布洛芬", "right": "芬必得", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                ],
                "compliance_rules": [],
            }
        )
        self.lexicon.publish_from_dict(
            {
                "version_id": "v2",
                "channel": "app_search",
                "effective_from": "2026-12-10T00:00:00Z",
                "effective_to": "2026-12-20T00:00:00Z",
                "bucket_start": 0,
                "bucket_end": 100,
                "synonym_pairs": [
                    {"left": "布洛芬", "right": "芬必得", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                    {"left": "布洛芬", "right": "异丁苯丙酸", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                ],
                "compliance_rules": [],
            }
        )

        res_v1 = self.lexicon.resolve_for_request(channel="app_search", user_id="u-1", evaluated_at="2026-12-05T00:00:00Z")
        first = self.expander.expand_for_resolution(res_v1, ["芬必得"])
        second = self.expander.expand_for_resolution(res_v1, ["芬必得"])
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertNotIn("异丁苯丙酸", second.all_expanded_terms)

        # Switch to v2 -> fingerprint changes -> cache must invalidate stale v1 entry!
        res_v2 = self.lexicon.resolve_for_request(channel="app_search", user_id="u-1", evaluated_at="2026-12-12T00:00:00Z")
        third = self.expander.expand_for_resolution(res_v2, ["芬必得"])
        self.assertFalse(third.cache_hit)
        self.assertIn("异丁苯丙酸", third.all_expanded_terms)
        stats = self.expander.cache_stats()
        self.assertGreaterEqual(stats.invalidations, 1)

    def test_rollback_invalidates_canary_alias_cache_trap54(self) -> None:
        """TRAP-54: Rolling back to v1 produces a fresh fingerprint so canary-only aliases disappear immediately."""
        self.lexicon.publish_from_dict(
            {
                "version_id": "v1",
                "channel": "app_search",
                "effective_from": "2026-12-01T00:00:00Z",
                "effective_to": "2026-12-10T00:00:00Z",
                "synonym_pairs": [
                    {"left": "对乙酰氨基酚", "right": "泰诺林", "atc_code": "N02BE01", "otc_class": "OTC_A"},
                ],
                "compliance_rules": [],
            }
        )
        self.lexicon.publish_from_dict(
            {
                "version_id": "v2",
                "channel": "app_search",
                "effective_from": "2026-12-10T00:00:00Z",
                "effective_to": "2026-12-20T00:00:00Z",
                "synonym_pairs": [
                    {"left": "对乙酰氨基酚", "right": "泰诺林", "atc_code": "N02BE01", "otc_class": "OTC_A"},
                    {"left": "对乙酰氨基酚", "right": "必理通", "atc_code": "N02BE01", "otc_class": "OTC_A"},
                ],
                "compliance_rules": [],
            }
        )

        res_v2 = self.lexicon.resolve_for_request(channel="app_search", user_id="u-2", evaluated_at="2026-12-12T00:00:00Z")
        out_v2 = self.expander.expand_for_resolution(res_v2, ["必理通"])
        self.assertEqual(len(out_v2.candidates), 1)

        self.lexicon.rollback_channel(
            channel="app_search",
            target_version_id="v1",
            reason="rollback test",
            extend_effective_to="2026-12-20T00:00:00Z",
        )
        res_after = self.lexicon.resolve_for_request(channel="app_search", user_id="u-2", evaluated_at="2026-12-12T00:00:00Z")
        out_after = self.expander.expand_for_resolution(res_after, ["必理通"])
        self.assertFalse(out_after.cache_hit)
        self.assertEqual(len(out_after.candidates), 0)
        self.assertEqual(out_after.unknown_terms, ("必理通",))

    def test_unknown_terms_and_matched_ratio_computation(self) -> None:
        """Partially matched queries record unknown terms and exact matched_ratio."""
        self.lexicon.publish_from_dict(
            {
                "version_id": "v1",
                "channel": "app_search",
                "effective_from": "2026-12-01T00:00:00Z",
                "effective_to": "2026-12-31T00:00:00Z",
                "synonym_pairs": [
                    {"left": "布洛芬", "right": "芬必得", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                ],
                "compliance_rules": [],
            }
        )
        res = self.lexicon.resolve_for_request(channel="app_search", user_id="u-3", evaluated_at="2026-12-02T00:00:00Z")
        out = self.expander.expand_for_resolution(res, ["芬必得", "退烧药"])
        self.assertEqual(len(out.candidates), 1)
        self.assertEqual(out.unknown_terms, ("退烧药",))
        self.assertAlmostEqual(out.matched_ratio, 0.5, places=4)

    def test_alias_cap_and_lru_eviction(self) -> None:
        """ExpanderPolicy caps emitted aliases per group and enforces bounded cache capacity."""
        small = GenericExpanderService(policy=ExpanderPolicy(cache_capacity=2, max_aliases_per_group=1))
        self.lexicon.publish_from_dict(
            {
                "version_id": "v1",
                "channel": "app_search",
                "effective_from": "2026-12-01T00:00:00Z",
                "effective_to": "2026-12-31T00:00:00Z",
                "synonym_pairs": [
                    {"left": "布洛芬", "right": "芬必得", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                    {"left": "布洛芬", "right": "美林", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                    {"left": "布洛芬", "right": "ibuprofen", "atc_code": "M01AE01", "otc_class": "OTC_B"},
                ],
                "compliance_rules": [],
            }
        )
        res = self.lexicon.resolve_for_request(channel="app_search", user_id="u-4", evaluated_at="2026-12-02T00:00:00Z")
        e1 = small.expand_for_resolution(res, ["布洛芬"])
        self.assertEqual(len(e1.candidates[0].aliases), 1)
        small.expand_for_resolution(res, ["芬必得"])
        small.expand_for_resolution(res, ["美林"])
        self.assertEqual(small.cache_stats().entries, 2)


if __name__ == "__main__":
    unittest.main()
