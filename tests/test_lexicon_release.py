"""Unit tests for M3 lexicon_release (including TRAP-25 effective interval overlap detection)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rx_synonym_router.core import (
    LexiconDatabase,
    LexiconOverlapError,
    LexiconVersionNotFoundError,
    QueryValidationError,
)
from rx_synonym_router.lexicon_release import LexiconReleaseService, ReleaseStatus


def _make_release(
    version_id: str,
    eff_from: str,
    eff_to: str,
    bucket_start: int = 0,
    bucket_end: int = 100,
    channel: str = "app_search",
) -> dict:
    return {
        "version_id": version_id,
        "channel": channel,
        "effective_from": eff_from,
        "effective_to": eff_to,
        "bucket_start": bucket_start,
        "bucket_end": bucket_end,
        "release_note": f"Release {version_id}",
        "synonym_pairs": [
            {"left": "布洛芬", "right": "芬必得", "atc_code": "M01AE01", "otc_class": "OTC_B"},
        ],
        "compliance_rules": [
            {
                "rule_id": "CMP-OTC-001",
                "term": "布洛芬",
                "action": "ALLOW_OTC",
                "risk_category": "OTC_ANALGESIC",
                "priority": 10,
                "notice_code": "OK_OTC_STANDARD",
                "reason": "OTC allowed",
            }
        ],
    }


class TestLexiconRelease(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_lex_rel_")
        self.db_path = Path(self._tmp.name) / "lexicon.db"
        self.db = LexiconDatabase(self.db_path, manifest_dir=Path(self._tmp.name) / "manifests")
        self.svc = LexiconReleaseService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_overlapping_time_and_bucket_rejected_trap25(self) -> None:
        """TRAP-25: Publishing a version whose [from, to) x [b_start, b_end) overlaps an active release fails."""
        self.svc.publish_from_dict(_make_release("v1", "2026-12-01T00:00:00Z", "2026-12-15T00:00:00Z", 0, 100))

        with self.assertRaises(LexiconOverlapError) as ctx:
            self.svc.publish_from_dict(_make_release("v2-bad", "2026-12-10T00:00:00Z", "2026-12-20T00:00:00Z", 20, 80))

        self.assertEqual(ctx.exception.details["conflicting_version_id"], "v1")
        # Transaction must roll back cleanly so v2-bad is not persisted.
        self.assertEqual([v.version_id for v in self.svc.list_versions()], ["v1"])

    def test_adjacent_time_boundaries_and_disjoint_canary_buckets_allowed_trap25(self) -> None:
        """TRAP-25: Half-open adjacent windows (end_a == start_b) and disjoint canary buckets [0,50)/[50,100) coexist."""
        self.svc.publish_from_dict(_make_release("v1", "2026-12-01T00:00:00Z", "2026-12-15T00:00:00Z", 0, 100))
        self.svc.publish_from_dict(_make_release("v2-canary", "2026-12-15T00:00:00Z", "2026-12-31T00:00:00Z", 0, 50))
        self.svc.publish_from_dict(_make_release("v2-control", "2026-12-15T00:00:00Z", "2026-12-31T00:00:00Z", 50, 100))

        versions = self.svc.list_versions("app_search")
        self.assertEqual(len(versions), 3)

    def test_canary_bucket_deterministic_routing(self) -> None:
        """Users hash deterministically into [0, 50) canary vs [50, 100) control dictionary versions."""
        self.svc.publish_from_dict(_make_release("v2-canary", "2026-12-15T00:00:00Z", "2026-12-31T00:00:00Z", 0, 50))
        self.svc.publish_from_dict(_make_release("v2-control", "2026-12-15T00:00:00Z", "2026-12-31T00:00:00Z", 50, 100))

        canary_uid = next(f"u-{i}" for i in range(200) if self.svc.preview_user_bucket("app_search", f"u-{i}") < 50)
        control_uid = next(f"u-{i}" for i in range(200) if self.svc.preview_user_bucket("app_search", f"u-{i}") >= 50)

        r_can = self.svc.resolve_for_request(channel="app_search", user_id=canary_uid, evaluated_at="2026-12-16T00:00:00Z")
        r_ctl = self.svc.resolve_for_request(channel="app_search", user_id=control_uid, evaluated_at="2026-12-16T00:00:00Z")

        self.assertEqual(r_can.version_id, "v2-canary")
        self.assertEqual(r_ctl.version_id, "v2-control")

    def test_transactional_rollback_updates_status_fingerprint_and_manifest(self) -> None:
        """Rollback marks newer releases ROLLED_BACK, restores target to [0,100), and writes atomic manifest."""
        v1 = self.svc.publish_from_dict(_make_release("v1", "2026-12-01T00:00:00Z", "2026-12-15T00:00:00Z", 0, 100))
        self.svc.publish_from_dict(_make_release("v2", "2026-12-15T00:00:00Z", "2026-12-31T00:00:00Z", 0, 100))

        receipt = self.svc.rollback_channel(
            channel="app_search",
            target_version_id="v1",
            reason="false positive embargo in v2",
            operator="qa-bot",
            extend_effective_to="2026-12-31T00:00:00Z",
        )

        self.assertEqual(receipt.rolled_back_versions, ("v2",))
        self.assertEqual(receipt.restored_version_id, "v1")
        self.assertNotEqual(receipt.restored_fingerprint, v1.spec.fingerprint)
        self.assertTrue(Path(receipt.manifest_path).is_file())

        by_id = {s.version_id: s for s in self.svc.list_versions("app_search")}
        self.assertEqual(by_id["v2"].status, ReleaseStatus.ROLLED_BACK)
        self.assertEqual(by_id["v1"].status, ReleaseStatus.ACTIVE)

    def test_uncovered_timestamp_raises_version_not_found(self) -> None:
        """Querying outside any active effective window raises LexiconVersionNotFoundError."""
        self.svc.publish_from_dict(_make_release("v1", "2026-12-01T00:00:00Z", "2026-12-10T00:00:00Z", 0, 100))
        with self.assertRaises(LexiconVersionNotFoundError):
            self.svc.resolve_for_request(
                channel="app_search",
                user_id="u-1",
                evaluated_at="2026-12-10T00:00:00Z",  # exact half-open end is excluded
                fallback_channel=None,
            )

    def test_invalid_bounds_and_wal_mode_check(self) -> None:
        """Reversed effective dates or invalid buckets fail validation; SQLite WAL mode is enabled."""
        self.assertEqual(self.db.get_journal_mode(), "wal")
        with self.assertRaises(QueryValidationError):
            self.svc.publish_from_dict(_make_release("v-bad-time", "2026-12-15T00:00:00Z", "2026-12-01T00:00:00Z"))
        with self.assertRaises(QueryValidationError):
            self.svc.publish_from_dict(_make_release("v-bad-bkt", "2026-12-01T00:00:00Z", "2026-12-15T00:00:00Z", 60, 40))


if __name__ == "__main__":
    unittest.main()
