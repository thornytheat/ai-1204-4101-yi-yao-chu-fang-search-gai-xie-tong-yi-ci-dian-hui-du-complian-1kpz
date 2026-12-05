"""Tests for multi-version parallel segmentation, vocab isolation adjudication, version pinning,
idempotent publish/rollback, and single-bucket canary withdrawal.

Covers the grayscale release entry requirements:
* strict per-version vocab isolation keeps baseline segmentation stable and rollback reproducible;
* a system-adjudicated isolation decision (default STRICT_VERSION) is recorded with its rationale;
* one rewrite pins one dictionary version from tokenization through to the audit receipt, even
  under concurrent publish/rollback;
* re-publish and rollback are idempotent, and single-bucket withdrawal never harms neighbours.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from rx_synonym_router.api import RouterAppContext, dispatch
from rx_synonym_router.core import (
    LexiconDatabase,
    LexiconOverlapError,
    load_rx_policy,
)
from rx_synonym_router.lexicon_release import (
    LexiconReleaseService,
    ReleaseStatus,
    VersionVocabArbiter,
    VocabIsolationMode,
)
from rx_synonym_router.lexicon_release.version_vocab import extract_version_vocab
from rx_synonym_router.pharma_tokenizer.service import PharmaTokenizerService
from rx_synonym_router.rewrite_audit_log.service import RewriteAuditOrchestrator


def _version_payload(
    version_id: str,
    *,
    channel: str = "app_search",
    eff_from: str = "2026-12-01T00:00:00Z",
    eff_to: str = "2026-12-31T00:00:00Z",
    bucket_start: int = 0,
    bucket_end: int = 100,
    pairs: list[list[str]] | None = None,
    rules: list[str] | None = None,
) -> dict:
    synonym_pairs = [
        {
            "left": left,
            "right": right,
            "atc_code": "M01AE01",
            "otc_class": "OTC_B",
        }
        for left, right in (pairs or [["布洛芬", "芬必得"]])
    ]
    compliance_rules = [
        {
            "rule_id": f"CMP-{idx:03d}",
            "term": term,
            "action": "ALLOW_OTC",
            "risk_category": "OTC_ANALGESIC",
            "priority": 10,
            "notice_code": "OK_OTC_STANDARD",
            "reason": "test rule",
        }
        for idx, term in enumerate(rules or [])
    ]
    return {
        "version_id": version_id,
        "channel": channel,
        "effective_from": eff_from,
        "effective_to": eff_to,
        "bucket_start": bucket_start,
        "bucket_end": bucket_end,
        "release_note": f"release {version_id}",
        "synonym_pairs": synonym_pairs,
        "compliance_rules": compliance_rules,
    }


class TestVocabIsolationAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_vocab_iso_")
        self.db = LexiconDatabase(
            Path(self._tmp.name) / "lex.db",
            manifest_dir=Path(self._tmp.name) / "manifests",
        )
        self.svc = LexiconReleaseService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_ruling_is_strict_version_with_rationale(self) -> None:
        """The system adjudicates STRICT_VERSION by default and writes down evidence + rationale."""
        decision = self.svc.vocab_isolation_decision
        self.assertEqual(decision.mode, VocabIsolationMode.STRICT_VERSION)
        self.assertTrue(decision.rationale.strip())
        self.assertGreaterEqual(len(decision.evidence), 2)

    def test_only_cjk_terms_enter_segmentation_vocab(self) -> None:
        """Latin aliases are excluded; CJK synonym and compliance terms are admitted per version."""
        payload = self.svc.publish_from_dict(
            _version_payload(
                "v-mix",
                pairs=[["布洛芬", "ibuprofen"], ["布洛芬", "芬必得"]],
                rules=["对乙酰氨基酚"],
            )
        )
        vocab = extract_version_vocab(payload)
        self.assertIn("布洛芬", vocab)
        self.assertIn("芬必得", vocab)
        self.assertIn("对乙酰氨基酚", vocab)
        self.assertNotIn("ibuprofen", vocab)

    def test_strict_isolation_confines_canary_vocab_to_canary_buckets(self) -> None:
        """Under STRICT_VERSION, baseline requests never segment on canary-only compound abbreviations."""
        # v1 baseline full bucket; v2 canary on buckets [0, 50) adding a new compound abbrev.
        self.svc.publish_from_dict(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        self.svc.publish_from_dict(
            _version_payload(
                "v2-canary",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=0,
                bucket_end=50,
                pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
            )
        )
        # A disjoint control version covers [50, 100) during the canary window.
        self.svc.publish_from_dict(
            _version_payload(
                "v2-control",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=50,
                bucket_end=100,
                pairs=[["布洛芬", "芬必得"]],
            )
        )

        canary_uid = next(
            f"u-{i}" for i in range(500) if self.svc.preview_user_bucket("app_search", f"u-{i}") < 50
        )
        control_uid = next(
            f"u-{i}" for i in range(500) if self.svc.preview_user_bucket("app_search", f"u-{i}") >= 50
        )

        canary_res = self.svc.resolve_for_request(
            channel="app_search", user_id=canary_uid, evaluated_at="2026-12-16T00:00:00Z"
        )
        control_res = self.svc.resolve_for_request(
            channel="app_search", user_id=control_uid, evaluated_at="2026-12-16T00:00:00Z"
        )

        self.assertEqual(canary_res.version_id, "v2-canary")
        self.assertEqual(control_res.version_id, "v2-control")
        self.assertIn("芬布缓释", canary_res.segmentation_vocab)
        self.assertNotIn("芬布缓释", control_res.segmentation_vocab)
        self.assertEqual(canary_res.vocab_isolation.mode, VocabIsolationMode.STRICT_VERSION)
        self.assertTrue(canary_res.pinned_at)

        tokenizer = PharmaTokenizerService()
        # The same raw query tokenizes differently only where the canary vocab is pinned.
        canary_norm = tokenizer.tokenize_with_vocab("芬布缓释胶囊300mg", canary_res.segmentation_vocab)
        control_norm = tokenizer.tokenize_with_vocab("芬布缓释胶囊300mg", control_res.segmentation_vocab)
        canary_texts = canary_norm.token_texts
        control_texts = control_norm.token_texts
        self.assertIn("芬布缓释", canary_texts)
        self.assertNotIn("芬布缓释", control_texts)
        # Offset fidelity must survive version-pinned segmentation.
        self.assertTrue(tokenizer.verify_span_integrity(canary_norm))
        self.assertTrue(tokenizer.verify_span_integrity(control_norm))

    def test_shared_channel_mode_pools_vocab_across_versions(self) -> None:
        """An explicit SHARED_CHANNEL policy makes canary terms visible to baseline bucket requests."""
        shared_arbiter = VersionVocabArbiter(
            policy_mapping={"vocab_isolation_mode": "SHARED_CHANNEL"}
        )
        self.assertEqual(shared_arbiter.mode, VocabIsolationMode.SHARED_CHANNEL)
        svc = LexiconReleaseService(self.db, vocab_arbiter=shared_arbiter)
        svc.publish_from_dict(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        svc.publish_from_dict(
            _version_payload(
                "v2-canary",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=0,
                bucket_end=50,
                pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
            )
        )
        svc.publish_from_dict(
            _version_payload(
                "v2-control",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=50,
                bucket_end=100,
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        control_uid = next(
            f"u-{i}" for i in range(500) if svc.preview_user_bucket("app_search", f"u-{i}") >= 50
        )
        control_res = svc.resolve_for_request(
            channel="app_search", user_id=control_uid, evaluated_at="2026-12-16T00:00:00Z"
        )
        # Shared pool leaks the canary-only compound abbreviation into the control/baseline bucket.
        self.assertIn("芬布缓释", control_res.segmentation_vocab)
        self.assertEqual(control_res.vocab_isolation.mode, VocabIsolationMode.SHARED_CHANNEL)


class TestIdempotentPublishAndRollback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_idem_")
        self.db = LexiconDatabase(
            Path(self._tmp.name) / "lex.db",
            manifest_dir=Path(self._tmp.name) / "manifests",
        )
        self.svc = LexiconReleaseService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_republish_identical_payload_is_idempotent_noop(self) -> None:
        payload = _version_payload(
            "v1",
            eff_from="2026-12-01T00:00:00Z",
            eff_to="2026-12-15T00:00:00Z",
        )
        first = self.svc.publish_from_dict(payload)
        second = self.svc.publish_from_dict(dict(payload))
        self.assertFalse(first.idempotent_replayed)
        self.assertTrue(second.idempotent_replayed)
        self.assertEqual(first.spec.fingerprint, second.spec.fingerprint)
        # No duplicate rows: still exactly one registered version.
        self.assertEqual(len(self.svc.list_versions()), 1)

    def test_republish_same_id_with_different_content_rejected(self) -> None:
        self.svc.publish_from_dict(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        mutated = _version_payload(
            "v1",
            eff_from="2026-12-01T00:00:00Z",
            eff_to="2026-12-15T00:00:00Z",
            pairs=[["布洛芬", "美林"]],
        )
        with self.assertRaises(LexiconOverlapError):
            self.svc.publish_from_dict(mutated)

    def test_rollback_is_idempotent_with_stable_event_id(self) -> None:
        self.svc.publish_from_dict(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
            )
        )
        self.svc.publish_from_dict(
            _version_payload(
                "v2",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
            )
        )
        first = self.svc.rollback_channel(
            channel="app_search",
            target_version_id="v1",
            reason="first rollback",
            extend_effective_to="2026-12-31T00:00:00Z",
        )
        second = self.svc.rollback_channel(
            channel="app_search",
            target_version_id="v1",
            reason="duplicate rollback",
            extend_effective_to="2026-12-31T00:00:00Z",
        )
        self.assertFalse(first.idempotent_replayed)
        self.assertTrue(second.idempotent_replayed)
        self.assertEqual(first.event_id, second.event_id)
        self.assertEqual(second.rolled_back_versions, ())
        # Exactly one rollback event row exists despite two calls.
        events = self.svc.list_rollback_events("app_search")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_id"], first.event_id)
        by_id = {s.version_id: s for s in self.svc.list_versions("app_search")}
        self.assertEqual(by_id["v1"].status, ReleaseStatus.ACTIVE)
        self.assertEqual(by_id["v2"].status, ReleaseStatus.ROLLED_BACK)


class TestSingleBucketWithdrawal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_withdraw_")
        self.db = LexiconDatabase(
            Path(self._tmp.name) / "lex.db",
            manifest_dir=Path(self._tmp.name) / "manifests",
        )
        self.svc = LexiconReleaseService(self.db)
        self.svc.publish_from_dict(
            _version_payload(
                "v2-canary",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=0,
                bucket_end=25,
                pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
            )
        )
        self.svc.publish_from_dict(
            _version_payload(
                "v2-mid",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=25,
                bucket_end=50,
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        self.svc.publish_from_dict(
            _version_payload(
                "v2-control",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=50,
                bucket_end=100,
                pairs=[["布洛芬", "芬必得"]],
            )
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_withdraw_one_bucket_leaves_neighbours_untouched(self) -> None:
        receipt = self.svc.withdraw_canary_version(
            channel="app_search",
            version_id="v2-canary",
            reason="canary anomaly",
        )
        self.assertEqual(receipt.withdrawn_bucket_range, (0, 25))
        self.assertEqual(
            set(receipt.unaffected_active_versions), {"v2-mid", "v2-control"}
        )
        by_id = {s.version_id: s for s in self.svc.list_versions("app_search")}
        self.assertEqual(by_id["v2-canary"].status, ReleaseStatus.ROLLED_BACK)
        self.assertEqual(by_id["v2-mid"].status, ReleaseStatus.ACTIVE)
        self.assertEqual(by_id["v2-control"].status, ReleaseStatus.ACTIVE)
        self.assertTrue(Path(receipt.manifest_path).is_file())

        # Neighbouring bucket routing keeps working against its own version.
        mid_uid = next(
            f"u-{i}"
            for i in range(500)
            if 25 <= self.svc.preview_user_bucket("app_search", f"u-{i}") < 50
        )
        resolution = self.svc.resolve_for_request(
            channel="app_search", user_id=mid_uid, evaluated_at="2026-12-16T00:00:00Z"
        )
        self.assertEqual(resolution.version_id, "v2-mid")

    def test_withdrawal_is_idempotent(self) -> None:
        first = self.svc.withdraw_canary_version(
            channel="app_search", version_id="v2-canary", reason="pull"
        )
        second = self.svc.withdraw_canary_version(
            channel="app_search", version_id="v2-canary", reason="pull again"
        )
        self.assertFalse(first.idempotent_replayed)
        self.assertTrue(second.idempotent_replayed)
        self.assertEqual(first.event_id, second.event_id)
        # Neighbours remain active after the repeated no-op.
        by_id = {s.version_id: s for s in self.svc.list_versions("app_search")}
        self.assertEqual(by_id["v2-mid"].status, ReleaseStatus.ACTIVE)
        self.assertEqual(by_id["v2-control"].status, ReleaseStatus.ACTIVE)


class TestVersionPinnedRewrite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_pin_")
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "lex.db"
        self.manifest_dir = self.tmp_path / "manifests"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build(self) -> RewriteAuditOrchestrator:
        db = LexiconDatabase(self.db_path, manifest_dir=self.manifest_dir)
        return RewriteAuditOrchestrator(db=db, policy=load_rx_policy())

    def test_receipt_carries_version_aligned_isolation_and_pinning(self) -> None:
        orch = self._build()
        orch.publish_lexicon(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        orch.publish_lexicon(
            _version_payload(
                "v2-canary",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=0,
                bucket_end=50,
                pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
            )
        )
        orch.publish_lexicon(
            _version_payload(
                "v2-control",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=50,
                bucket_end=100,
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        canary_uid = next(
            f"u-{i}"
            for i in range(500)
            if orch.lexicon.preview_user_bucket("app_search", f"u-{i}") < 50
        )
        outcome = orch.execute_rewrite(
            raw_query="芬布缓释胶囊300mg",
            user_id=canary_uid,
            channel="app_search",
            request_id="req-pin-1",
            evaluated_at="2026-12-16T08:00:00Z",
        )
        self.assertEqual(outcome.lexicon["version_id"], "v2-canary")
        self.assertEqual(
            outcome.lexicon["vocab_isolation"]["mode"], "STRICT_VERSION"
        )
        self.assertGreater(outcome.lexicon["segmentation_vocab_size"], 0)
        self.assertTrue(outcome.lexicon["pinned_at"])
        lex_lineage = next(
            stage
            for stage in outcome.receipt.lineage
            if stage.module_name == "lexicon_release"
        )
        self.assertEqual(lex_lineage.summary["version_id"], "v2-canary")
        self.assertEqual(lex_lineage.summary["vocab_isolation_mode"], "STRICT_VERSION")
        self.assertIn("vocab_isolation_rationale", lex_lineage.summary)
        # Receipt version/fingerprint must match the resolution that drove segmentation.
        self.assertEqual(outcome.receipt.lexicon_version_id, "v2-canary")
        self.assertEqual(
            outcome.receipt.lexicon_fingerprint, outcome.lexicon["fingerprint"]
        )

    def test_concurrent_switch_keeps_each_rewrite_on_one_version(self) -> None:
        """Under concurrent rollback pressure every completed rewrite stays internally version-consistent."""
        orch = self._build()
        orch.publish_lexicon(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        orch.publish_lexicon(
            _version_payload(
                "v2-canary",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=0,
                bucket_end=50,
                pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
            )
        )
        orch.publish_lexicon(
            _version_payload(
                "v2-control",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=50,
                bucket_end=100,
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        canary_uids = [
            f"u-c-{i}"
            for i in range(500)
            if orch.lexicon.preview_user_bucket("app_search", f"u-c-{i}") < 50
        ][:12]
        errors: list[BaseException] = []
        receipts: list = []
        barrier = threading.Barrier(len(canary_uids) + 1)

        def worker(uid: str) -> None:
            barrier.wait()
            try:
                outcome = orch.execute_rewrite(
                    raw_query="芬布缓释 布洛芬 300mg",
                    user_id=uid,
                    channel="app_search",
                    evaluated_at="2026-12-16T08:00:00Z",
                )
                receipts.append(outcome)
            except BaseException as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(uid,)) for uid in canary_uids]
        for thread in threads:
            thread.start()
        barrier.wait()
        # Concurrently roll the channel back to v1 while workers are rewriting.
        orch.rollback_and_reconcile(
            channel="app_search",
            target_version_id="v1",
            reason="concurrent switch test",
            extend_effective_to="2026-12-31T00:00:00Z",
        )
        for thread in threads:
            thread.join(timeout=15)

        self.assertEqual(errors, [])
        self.assertEqual(len(receipts), len(canary_uids))
        allowed = {"v1", "v2-canary"}
        for outcome in receipts:
            # Each receipt is self-consistent: receipt, lexicon block, and expansion share one version.
            self.assertIn(outcome.lexicon["version_id"], allowed)
            self.assertEqual(
                outcome.receipt.lexicon_version_id,
                outcome.lexicon["version_id"],
            )
            self.assertEqual(
                outcome.expansion["version_id"],
                outcome.lexicon["version_id"],
            )
            self.assertEqual(
                outcome.expansion["lexicon_fingerprint"],
                outcome.lexicon["fingerprint"],
            )
            self.assertEqual(
                outcome.receipt.lexicon_fingerprint,
                outcome.lexicon["fingerprint"],
            )
        chain_ok, total = orch.verify_audit_chain()
        self.assertTrue(chain_ok)
        self.assertEqual(total, len(canary_uids))

    def test_rollback_removes_canary_segmentation_drift(self) -> None:
        """After rollback the canary-only compound abbreviation no longer segments for anyone."""
        orch = self._build()
        orch.publish_lexicon(
            _version_payload(
                "v1",
                eff_from="2026-12-01T00:00:00Z",
                eff_to="2026-12-15T00:00:00Z",
                pairs=[["布洛芬", "芬必得"]],
            )
        )
        orch.publish_lexicon(
            _version_payload(
                "v2-canary",
                eff_from="2026-12-15T00:00:00Z",
                eff_to="2026-12-31T00:00:00Z",
                bucket_start=0,
                bucket_end=100,
                pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
            )
        )
        uid = "u-drift-1"
        before = orch.execute_rewrite(
            raw_query="芬布缓释胶囊300mg",
            user_id=uid,
            channel="app_search",
            evaluated_at="2026-12-16T08:00:00Z",
        )
        self.assertEqual(before.lexicon["version_id"], "v2-canary")
        self.assertIn("芬布缓释", self._vocab_of(orch, "v2-canary"))

        orch.rollback_and_reconcile(
            channel="app_search",
            target_version_id="v1",
            reason="remove canary drift",
            extend_effective_to="2026-12-31T00:00:00Z",
        )
        after = orch.execute_rewrite(
            raw_query="芬布缓释胶囊300mg",
            user_id=uid,
            channel="app_search",
            evaluated_at="2026-12-16T09:00:00Z",
        )
        self.assertEqual(after.lexicon["version_id"], "v1")
        # v1's pinned vocab does not contain the withdrawn abbreviation: no residual drift.
        self.assertNotIn("芬布缓释", self._vocab_of(orch, "v1"))
        # Token stream no longer splits on the canary term: no '芬布缓释' token produced.
        tokenizer = PharmaTokenizerService()
        norm = tokenizer.tokenize_with_vocab(
            "芬布缓释胶囊300mg",
            orch.lexicon.resolve_for_request(
                channel="app_search", user_id=uid, evaluated_at="2026-12-16T09:00:00Z"
            ).segmentation_vocab,
        )
        self.assertNotIn("芬布缓释", norm.token_texts)

    @staticmethod
    def _vocab_of(orch: RewriteAuditOrchestrator, version_id: str) -> frozenset[str]:
        return orch.lexicon.segmentation_vocab_for_version(version_id)


class TestWithdrawalHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_http_wd_")
        self.db_path = Path(self._tmp.name) / "e2e.db"
        self.manifest_dir = Path(self._tmp.name) / "manifests"
        self.ctx = RouterAppContext(
            self.db_path, manifest_dir=self.manifest_dir, auto_seed_baseline=False
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_withdraw_endpoint_and_idempotent_publish_status(self) -> None:
        payload = _version_payload(
            "v-can",
            bucket_start=0,
            bucket_end=25,
            eff_from="2026-12-15T00:00:00Z",
            eff_to="2026-12-31T00:00:00Z",
            pairs=[["布洛芬", "芬必得"], ["芬布缓释", "布洛芬"]],
        )
        status_first, body_first = dispatch(
            "POST", "/api/lexicon/publish", payload, None, self.ctx
        )
        self.assertEqual(status_first, 201)
        self.assertFalse(body_first["idempotent_replayed"])
        status_second, body_second = dispatch(
            "POST", "/api/lexicon/publish", dict(payload), None, self.ctx
        )
        self.assertEqual(status_second, 200)
        self.assertTrue(body_second["idempotent_replayed"])

        status_wd, body_wd = dispatch(
            "POST",
            "/api/lexicon/withdraw",
            {"version_id": "v-can", "channel": "app_search", "reason": "http pull"},
            None,
            self.ctx,
        )
        self.assertEqual(status_wd, 200)
        self.assertEqual(body_wd["withdrawal"]["withdrawn_version_id"], "v-can")
        self.assertFalse(body_wd["idempotent_replayed"])

        status_wd2, body_wd2 = dispatch(
            "POST",
            "/api/lexicon/withdraw",
            {"version_id": "v-can", "channel": "app_search", "reason": "http pull again"},
            None,
            self.ctx,
        )
        self.assertEqual(status_wd2, 200)
        self.assertTrue(body_wd2["idempotent_replayed"])


if __name__ == "__main__":
    unittest.main()
