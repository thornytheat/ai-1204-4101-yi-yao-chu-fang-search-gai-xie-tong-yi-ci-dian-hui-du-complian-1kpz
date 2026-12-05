"""Structured CLI entrypoint for pharmaceutical search query rewriting and lexicon release ops."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from rx_synonym_router.core import (
    LexiconDatabase,
    LexiconOverlapError,
    RouterError,
    load_rx_policy,
)
from rx_synonym_router.rewrite_audit_log.service import RewriteAuditOrchestrator


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _sample_dir() -> Path:
    return _project_root() / "sample_data"


def _build_orchestrator(db_path: Path, manifest_dir: Path | None = None) -> RewriteAuditOrchestrator:
    db = LexiconDatabase(db_path=db_path, manifest_dir=manifest_dir)
    policy = load_rx_policy()
    return RewriteAuditOrchestrator(db=db, policy=policy)


def _ensure_baseline_seeded(orch: RewriteAuditOrchestrator) -> None:
    if not orch.lexicon.list_versions():
        baseline = _sample_dir() / "lexicon_v1_baseline.json"
        if baseline.is_file():
            orch.publish_lexicon_file(baseline)


def _find_bucket_user(orch: RewriteAuditOrchestrator, channel: str, low: int, high: int) -> str:
    for idx in range(1, 500):
        uid = f"u-canary-{idx:04d}"
        bucket = orch.lexicon.preview_user_bucket(channel, uid)
        if low <= bucket < high:
            return uid
    return "u-canary-0001"


def run_demo_scenario(db_override: str | None = None) -> dict[str, Any]:
    """Run an end-to-end normal scenario: baseline v1, canary v2, rewrite, and rollback."""
    with tempfile.TemporaryDirectory(prefix="rx_demo_") as tmp_dir:
        base_dir = Path(tmp_dir)
        db_path = Path(db_override) if db_override else base_dir / "demo.db"
        manifest_dir = base_dir / "manifests"
        orch = _build_orchestrator(db_path, manifest_dir)

        v1 = orch.publish_lexicon_file(_sample_dir() / "lexicon_v1_baseline.json")
        v2 = orch.publish_lexicon_file(_sample_dir() / "lexicon_v2_canary.json")

        normal_queries = json.loads((_sample_dir() / "rx_queries_normal.json").read_text(encoding="utf-8"))
        rewrites: list[dict[str, Any]] = []
        for item in normal_queries:
            outcome = orch.execute_rewrite(
                raw_query=item["query"],
                user_id=item["user_id"],
                channel=item["channel"],
                request_id=item["request_id"],
                evaluated_at=item["timestamp"],
            )
            rewrites.append(
                {
                    "request_id": outcome.request_id,
                    "raw_query": item["query"],
                    "lexicon_version_id": outcome.lexicon["version_id"],
                    "compliance_action": outcome.compliance["action"],
                    "dosage_keys": [s["canonical_key"] for s in outcome.dosage["specs"]],
                    "query_dsl": outcome.query_tree["dsl"],
                    "receipt_id": outcome.receipt.receipt_id,
                }
            )

        # Demonstrate canary v2 bucket activation followed by transactional rollback to v1.
        canary_user = _find_bucket_user(orch, "app_search", 0, 50)
        canary_outcome = orch.execute_rewrite(
            raw_query="必理通 对乙酰氨基酚 500mg",
            user_id=canary_user,
            channel="app_search",
            request_id="req-canary-v2",
            evaluated_at="2026-12-16T08:00:00Z",
        )
        rb_receipt, reconciliation = orch.rollback_and_reconcile(
            channel="app_search",
            target_version_id=v1.spec.version_id,
            reason="Canary validation complete; reverting channel to baseline v1",
            operator="release-cli",
            extend_effective_to="2026-12-31T00:00:00Z",
            replay_timestamp="2026-12-16T08:00:00Z",
        )
        post_rollback = orch.execute_rewrite(
            raw_query="必理通 对乙酰氨基酚 500mg",
            user_id=canary_user,
            channel="app_search",
            request_id="req-post-rollback",
            evaluated_at="2026-12-16T09:00:00Z",
        )
        chain_ok, total_receipts = orch.verify_audit_chain()

        return {
            "mode": "demo",
            "status": "ok",
            "journal_mode": orch.db.get_journal_mode(),
            "published_versions": [v1.spec.version_id, v2.spec.version_id],
            "normal_rewrite_count": len(rewrites),
            "rewrites": rewrites,
            "canary_check": {
                "user_id": canary_user,
                "pre_rollback_version": canary_outcome.lexicon["version_id"],
                "pre_rollback_terms": canary_outcome.expansion["all_expanded_terms"],
                "post_rollback_version": post_rollback.lexicon["version_id"],
                "post_rollback_terms": post_rollback.expansion["all_expanded_terms"],
                "rollback_event_id": rb_receipt.event_id,
                "reconciliation": reconciliation.to_dict(),
            },
            "cache_stats": orch.expander.cache_stats().to_dict(),
            "audit_chain": {"verified": chain_ok, "total_receipts": total_receipts},
        }


def run_degraded_scenario(db_override: str | None = None) -> dict[str, Any]:
    """Run degraded/adversarial inputs verifying TRAP-19/25/44/45/49/54 resilience."""
    with tempfile.TemporaryDirectory(prefix="rx_degraded_") as tmp_dir:
        base_dir = Path(tmp_dir)
        db_path = Path(db_override) if db_override else base_dir / "degraded.db"
        manifest_dir = base_dir / "manifests"
        orch = _build_orchestrator(db_path, manifest_dir)

        orch.publish_lexicon_file(_sample_dir() / "lexicon_v1_baseline.json")

        # Verify TRAP-25: overlapping dictionary window must be rejected cleanly.
        overlap_rejected = False
        overlap_error = ""
        try:
            orch.publish_lexicon_file(_sample_dir() / "lexicon_v2_overlap_conflict.json")
        except LexiconOverlapError as exc:
            overlap_rejected = True
            overlap_error = str(exc)

        degraded_queries = json.loads((_sample_dir() / "rx_queries_degraded.json").read_text(encoding="utf-8"))
        outcomes: list[dict[str, Any]] = []
        for item in degraded_queries:
            res = orch.execute_rewrite(
                raw_query=item["query"],
                user_id=item["user_id"],
                channel=item["channel"],
                request_id=item["request_id"],
                evaluated_at=item["timestamp"],
            )
            outcomes.append(
                {
                    "request_id": res.request_id,
                    "scenario": item["scenario"],
                    "raw_query": item["query"],
                    "normalized_query": res.receipt.normalized_query,
                    "compliance_action": res.compliance["action"],
                    "is_blocked": res.compliance["is_blocked"],
                    "is_ood_rejected": res.compliance["calibration"]["is_ood_rejected"],
                    "repeat_guard_triggers": res.query_tree["repeat_guard_triggers"],
                    "query_dsl": res.query_tree["dsl"],
                    "highlights": list(res.highlights),
                }
            )

        chain_ok, total_receipts = orch.verify_audit_chain()
        return {
            "mode": "degraded",
            "status": "ok",
            "overlap_guard": {
                "rejected": overlap_rejected,
                "error": overlap_error,
            },
            "degraded_case_count": len(outcomes),
            "outcomes": outcomes,
            "audit_chain": {"verified": chain_ok, "total_receipts": total_receipts},
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rx-synonym-router",
        description="Pharmaceutical Rx/OTC search query rewrite, lexicon canary, and compliance CLI.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLite WAL database path (defaults to RX_ROUTER_DB_PATH or isolated temp DB for demo/degraded).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal end-to-end rewrite, canary v2, and rollback demo.")
    sub.add_parser("degraded", help="Run degraded/dirty queries and overlap conflict stress checks.")

    p_pub = sub.add_parser("publish", help="Publish a dictionary release JSON file into SQLite WAL.")
    p_pub.add_argument("--file", required=True, help="Path to dictionary version JSON payload.")

    p_rb = sub.add_parser("rollback", help="Roll back a channel to a target dictionary version.")
    p_rb.add_argument("--channel", default="app_search", help="Target search channel.")
    p_rb.add_argument("--target-version", required=True, help="Version ID to restore.")
    p_rb.add_argument("--reason", default="operator_rollback", help="Rollback reason.")
    p_rb.add_argument("--operator", default="cli", help="Operator identity.")
    p_rb.add_argument("--extend-to", default=None, help="Optional extended effective_to UTC timestamp.")

    p_wd = sub.add_parser("withdraw", help="Withdraw one canary version from its buckets (neighbours untouched).")
    p_wd.add_argument("--channel", default="app_search", help="Target search channel.")
    p_wd.add_argument("--version", required=True, help="Canary version ID to withdraw.")
    p_wd.add_argument("--reason", default="operator_withdrawal", help="Withdrawal reason.")
    p_wd.add_argument("--operator", default="cli", help="Operator identity.")

    p_rw = sub.add_parser("rewrite", help="Execute a single patient query rewrite.")
    p_rw.add_argument("--query", required=True, help="Raw patient search query.")
    p_rw.add_argument("--user-id", default="u-cli-001", help="User identifier for canary bucketing.")
    p_rw.add_argument("--channel", default="app_search", help="Search channel.")
    p_rw.add_argument("--at", default="2026-12-01T12:00:00Z", help="Evaluation UTC timestamp.")

    p_aud = sub.add_parser("audit", help="Inspect persisted audit receipts and verify chain integrity.")
    p_aud.add_argument("--version-id", default=None, help="Filter by lexicon_version_id.")
    p_aud.add_argument("--action", default=None, help="Filter by compliance_action.")
    p_aud.add_argument("--limit", type=int, default=20, help="Maximum receipts to display.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            output = run_demo_scenario(args.db)
        elif args.command == "degraded":
            output = run_degraded_scenario(args.db)
        else:
            db_path = Path(args.db or os.environ.get("RX_ROUTER_DB_PATH", "/tmp/rx_synonym_router.db"))
            orch = _build_orchestrator(db_path)
            if args.command == "publish":
                payload = orch.publish_lexicon_file(args.file)
                output = {
                    "status": "published" if not payload.idempotent_replayed else "idempotent_replayed",
                    "idempotent_replayed": payload.idempotent_replayed,
                    "lexicon": payload.to_dict(),
                }
            elif args.command == "rollback":
                rb, rec = orch.rollback_and_reconcile(
                    channel=args.channel,
                    target_version_id=args.target_version,
                    reason=args.reason,
                    operator=args.operator,
                    extend_effective_to=args.extend_to,
                )
                output = {"status": "rolled_back", "receipt": rb.to_dict(), "reconciliation": rec.to_dict()}
            elif args.command == "withdraw":
                withdrawal = orch.withdraw_canary(
                    channel=args.channel,
                    version_id=args.version,
                    reason=args.reason,
                    operator=args.operator,
                )
                output = {
                    "status": "withdrawn" if not withdrawal.idempotent_replayed else "idempotent_replayed",
                    "withdrawal": withdrawal.to_dict(),
                }
            elif args.command == "rewrite":
                _ensure_baseline_seeded(orch)
                outcome = orch.execute_rewrite(
                    raw_query=args.query,
                    user_id=args.user_id,
                    channel=args.channel,
                    evaluated_at=args.at,
                )
                output = outcome.to_dict()
            elif args.command == "audit":
                receipts = orch.list_receipts(
                    lexicon_version_id=args.version_id,
                    compliance_action=args.action,
                    limit=args.limit,
                )
                chain_ok, total = orch.verify_audit_chain()
                output = {
                    "chain_verified": chain_ok,
                    "total_chain_records": total,
                    "returned": len(receipts),
                    "receipts": [r.to_dict() for r in receipts],
                }
            else:
                parser.error(f"Unknown command: {args.command}")
                return 2
    except RouterError as exc:
        print(json.dumps({"error": exc.code, "message": str(exc), "details": exc.details}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
