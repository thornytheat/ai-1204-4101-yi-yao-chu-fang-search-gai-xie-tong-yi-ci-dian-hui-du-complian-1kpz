"""Unit tests for M7 rewrite_audit_log."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rx_synonym_router.core import LexiconDatabase
from rx_synonym_router.rewrite_audit_log import AuditEventType, RewriteAuditOrchestrator

SAMPLE_V1 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v1_baseline.json"
SAMPLE_V2 = Path(__file__).resolve().parents[1] / "sample_data" / "lexicon_v2_canary.json"


class TestRewriteAuditLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_audit_")
        self.db = LexiconDatabase(
            Path(self._tmp.name) / "audit.db",
            manifest_dir=Path(self._tmp.name) / "manifests",
        )
        self.orch = RewriteAuditOrchestrator(self.db)
        self.orch.publish_lexicon_file(SAMPLE_V1)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_persisted_receipt_records_six_module_lineage_stages(self) -> None:
        """Executing a rewrite persists a receipt tracing all 6 upstream modules."""
        outcome = self.orch.execute_rewrite(
            raw_query="芬必得布洛芬缓释胶囊300mg",
            user_id="u-100",
            channel="app_search",
            evaluated_at="2026-12-05T10:00:00Z",
        )
        receipt = outcome.receipt
        stage_names = [s.module_name for s in receipt.lineage]
        self.assertEqual(
            stage_names,
            [
                "pharma_tokenizer",
                "dosage_extractor",
                "lexicon_release",
                "generic_expander",
                "rx_compliance_gate",
                "query_tree_builder",
            ],
        )
        self.assertEqual(receipt.event_type, AuditEventType.REWRITE_ALLOWED)

    def test_hash_chain_verification_detects_tampering(self) -> None:
        """Tamper-evident SHA-256 chain passes normally and fails if a SQLite row is modified."""
        self.orch.execute_rewrite(raw_query="芬必得 300mg", user_id="u-1", evaluated_at="2026-12-05T10:00:00Z")
        self.orch.execute_rewrite(raw_query="杜冷丁 100mg", user_id="u-2", evaluated_at="2026-12-05T10:01:00Z")

        ok, count = self.orch.verify_audit_chain()
        self.assertTrue(ok)
        self.assertEqual(count, 2)

        with self.db.transaction() as conn:
            conn.execute("UPDATE rewrite_audit_receipts SET compliance_action = 'ALLOW_OTC' WHERE rowid = 2")

        tampered_ok, _ = self.orch.verify_audit_chain()
        self.assertFalse(tampered_ok)

    def test_blocked_and_ood_event_classification_and_filtering(self) -> None:
        """Receipts filter accurately by compliance_action and lexicon_version_id."""
        self.orch.execute_rewrite(raw_query="芬必得 300mg", user_id="u-1", evaluated_at="2026-12-05T10:00:00Z")
        self.orch.execute_rewrite(raw_query="三唑仑 0.25mg", user_id="u-2", evaluated_at="2026-12-05T10:01:00Z")
        self.orch.execute_rewrite(raw_query="xq9z-8841-alpha-flux-000", user_id="u-3", evaluated_at="2026-12-05T10:02:00Z")

        blocked = self.orch.list_receipts(compliance_action="BLOCK_CONTRABAND")
        ood = self.orch.list_receipts(compliance_action="DEFER_OOD_REVIEW")
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].event_type, AuditEventType.BLOCK_EMBARGO_ISSUED)
        self.assertEqual(len(ood), 1)
        self.assertEqual(ood[0].event_type, AuditEventType.OOD_DEFERRED)

    def test_version_lineage_summary_aggregates_actions_and_fingerprints(self) -> None:
        """summarize_version_lineage reports exact action breakdown and verified chain flag."""
        self.orch.execute_rewrite(raw_query="芬必得 300mg", user_id="u-1", evaluated_at="2026-12-05T10:00:00Z")
        self.orch.execute_rewrite(raw_query="立普妥 20mg", user_id="u-2", evaluated_at="2026-12-05T10:01:00Z")

        summary = self.orch.summarize_version_lineage("lex-2026.12.01-v1")
        self.assertEqual(summary.total_receipts, 2)
        self.assertEqual(summary.by_action.get("ALLOW_OTC"), 1)
        self.assertEqual(summary.by_action.get("REQUIRE_RX_VERIFY"), 1)
        self.assertTrue(summary.chain_verified)

    def test_rollback_reconciliation_detects_decision_deltas(self) -> None:
        """Rolling back canary v2 reports impacted receipts whose compliance or expansion changed."""
        self.orch.publish_lexicon_file(SAMPLE_V2)
        canary_uid = next(f"u-{i}" for i in range(200) if self.orch.lexicon.preview_user_bucket("app_search", f"u-{i}") < 50)

        self.orch.execute_rewrite(
            raw_query="右美沙芬 15mg",
            user_id=canary_uid,
            channel="app_search",
            evaluated_at="2026-12-18T00:00:00Z",
        )
        rb_receipt, rec = self.orch.rollback_and_reconcile(
            channel="app_search",
            target_version_id="lex-2026.12.01-v1",
            reason="reconcile canary",
            extend_effective_to="2026-12-31T00:00:00Z",
            replay_timestamp="2026-12-18T00:00:00Z",
        )

        self.assertEqual(rb_receipt.restored_version_id, "lex-2026.12.01-v1")
        self.assertEqual(rec.inspected_receipts, 1)
        self.assertEqual(len(rec.decision_deltas), 1)
        self.assertEqual(rec.decision_deltas[0]["before_action"], "BLOCK_CONTRABAND")
        self.assertEqual(rec.decision_deltas[0]["after_action"], "DEFER_OOD_REVIEW")

    def test_receipts_survive_new_orchestrator_instance_over_same_sqlite_wal(self) -> None:
        """Persisted dictionary versions and audit receipts survive process restart on the same DB."""
        self.orch.execute_rewrite(raw_query="泰诺林 100ml", user_id="u-persist", evaluated_at="2026-12-05T10:00:00Z")

        restarted_db = LexiconDatabase(self.db.db_path, manifest_dir=self.db.manifest_dir)
        restarted_orch = RewriteAuditOrchestrator(restarted_db)
        receipts = restarted_orch.list_receipts(limit=10)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].user_id, "u-persist")
        ok, total = restarted_orch.verify_audit_chain()
        self.assertTrue(ok)
        self.assertEqual(total, 1)


if __name__ == "__main__":
    unittest.main()
