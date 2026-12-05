"""End-to-end orchestrator wiring M1..M6 with persisted audit lineage and rollback reconciliation."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from rx_synonym_router.core import LexiconDatabase, load_rx_policy, now_utc_iso
from rx_synonym_router.dosage_extractor.contracts import DosagePolicy
from rx_synonym_router.dosage_extractor.service import DosageExtractorService
from rx_synonym_router.generic_expander.contracts import ExpanderPolicy
from rx_synonym_router.generic_expander.service import GenericExpanderService
from rx_synonym_router.lexicon_release.contracts import (
    BucketWithdrawalReceipt,
    LexiconVersionPayload,
    RollbackReceipt,
)
from rx_synonym_router.lexicon_release.service import LexiconReleaseService
from rx_synonym_router.lexicon_release.version_vocab import VersionVocabArbiter
from rx_synonym_router.pharma_tokenizer.contracts import TokenizerPolicy
from rx_synonym_router.pharma_tokenizer.service import PharmaTokenizerService
from rx_synonym_router.query_tree_builder.contracts import BeamGuardConfig
from rx_synonym_router.query_tree_builder.service import QueryTreeBuilderService
from rx_synonym_router.rx_compliance_gate.contracts import ComplianceAction, CompliancePolicy
from rx_synonym_router.rx_compliance_gate.service import RxComplianceGateService

from .contracts import (
    AuditEventType,
    ModuleLineageStage,
    PipelineOutcome,
    RewriteReceipt,
    RollbackReconciliation,
    VersionLineageSummary,
)
from .lineage_ledger import LineageLedgerStore


def _action_to_event_type(action: ComplianceAction) -> AuditEventType:
    if action == ComplianceAction.BLOCK_CONTRABAND:
        return AuditEventType.BLOCK_EMBARGO_ISSUED
    if action == ComplianceAction.REQUIRE_RX_VERIFY:
        return AuditEventType.REWRITE_RX_GATED
    if action == ComplianceAction.DEFER_OOD_REVIEW:
        return AuditEventType.OOD_DEFERRED
    return AuditEventType.REWRITE_ALLOWED


class RewriteAuditOrchestrator:
    """Coordinates query tokenization, dosage parsing, lexicon canary resolution, compliance, AST, and audit."""

    def __init__(
        self,
        db: LexiconDatabase,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self.policy = policy if policy is not None else load_rx_policy()
        self.tokenizer = PharmaTokenizerService(
            policy=TokenizerPolicy.from_mapping(self.policy.get("tokenizer"))
        )
        self.dosage = DosageExtractorService(
            policy=DosagePolicy.from_mapping(self.policy.get("dosage"))
        )
        # System-adjudicated vocab isolation scope (default STRICT_VERSION), policy overridable.
        self._vocab_arbiter = VersionVocabArbiter(
            policy_mapping=self.policy.get("lexicon_release")
        )
        self.lexicon = LexiconReleaseService(db, vocab_arbiter=self._vocab_arbiter)
        self.expander = GenericExpanderService(
            policy=ExpanderPolicy.from_mapping(self.policy.get("expander"))
        )
        self.compliance = RxComplianceGateService(
            policy=CompliancePolicy.from_mapping(self.policy.get("compliance"))
        )
        self.tree_builder = QueryTreeBuilderService(
            config=BeamGuardConfig.from_mapping(self.policy.get("beam_rewriter"))
        )
        self._ledger = LineageLedgerStore(db)

    def publish_lexicon(self, raw_payload: dict[str, Any]) -> LexiconVersionPayload:
        """Publish a new dictionary release and cache its fingerprint-pinned segmentation vocab.

        No global tokenizer mutation: the canary's compound abbreviations stay confined to
        requests that resolve to the new version (STRICT_VERSION isolation).
        """
        return self.lexicon.publish_from_dict(raw_payload)

    def publish_lexicon_file(self, json_path: str | Path) -> LexiconVersionPayload:
        """Publish a dictionary release loaded from a JSON file."""
        return self.lexicon.publish_from_file(json_path)

    def withdraw_canary(
        self,
        *,
        channel: str,
        version_id: str,
        reason: str,
        operator: str = "system",
    ) -> BucketWithdrawalReceipt:
        """Withdraw one canary version from its buckets and drop its fingerprint-scoped caches."""
        prior_specs = {s.version_id: s for s in self.lexicon.list_versions(channel=channel)}
        receipt = self.lexicon.withdraw_canary_version(
            channel=channel,
            version_id=version_id,
            reason=reason,
            operator=operator,
        )
        withdrawn_fp = prior_specs.get(version_id)
        if withdrawn_fp is not None:
            self.expander.invalidate_fingerprint(withdrawn_fp.fingerprint)
            self._vocab_arbiter.forget_fingerprint(
                withdrawn_fp.fingerprint, channel=channel
            )
        return receipt

    def execute_rewrite(
        self,
        *,
        raw_query: str,
        user_id: str = "u-anonymous",
        channel: str | None = None,
        request_id: str | None = None,
        evaluated_at: str | None = None,
    ) -> PipelineOutcome:
        """Execute full 7-module pharmaceutical search query rewrite and persist audit receipt."""
        eff_channel = channel or str(self.policy.get("default_channel", "app_search"))
        eff_req_id = request_id or f"req-{uuid.uuid4().hex[:10]}"
        eff_time = evaluated_at or now_utc_iso()

        # Stage 1: Resolve AND PIN the active dictionary release for (channel, user_id, timestamp).
        # The immutable CanaryResolution carries the adjudicated segmentation vocabulary snapshot,
        # so concurrent publish/rollback cannot switch versions mid-rewrite (single-version contract).
        resolution = self.lexicon.resolve_for_request(
            channel=eff_channel,
            user_id=user_id,
            evaluated_at=eff_time,
        )

        # Stage 2: NFKC normalization & offset-aligned tokenization (M1) using ONLY the pinned
        # version's vocabulary — canary compound abbreviations never leak to baseline buckets.
        normalized = self.tokenizer.tokenize_with_vocab(raw_query, resolution.segmentation_vocab)

        # Stage 3: Dosage strength, pack count, and formulation extraction (M2).
        dosage_res = self.dosage.extract(normalized)

        # Stage 4: Order-independent canonical generic expansion with fingerprint-scoped cache (M4).
        expansion_res = self.expander.expand_for_resolution(resolution, dosage_res.residual_terms)

        # Stage 5: Priority-resolved compliance embargo & calibrated OOD rejection (M5).
        verdict = self.compliance.evaluate(
            resolution=resolution,
            normalized=normalized,
            dosage=dosage_res,
            expansion=expansion_res,
        )

        # Stage 6: Beam-guarded Boolean/Boosted query rewrite tree compilation (M6).
        tree = self.tree_builder.build_tree(
            normalized=normalized,
            dosage=dosage_res,
            expansion=expansion_res,
            verdict=verdict,
        )

        matched_surface = {c.source_term for c in expansion_res.candidates}
        if verdict.winning_rule is not None:
            matched_surface.add(verdict.winning_rule.term)
        highlights = tuple(self.tokenizer.build_highlight_spans(normalized, matched_surface))

        # Stage 7: Persist tamper-evident multi-module lineage receipt (M7).
        lineage = (
            ModuleLineageStage(
                module_name="pharma_tokenizer",
                status="ok",
                summary={
                    "token_count": len(normalized.tokens),
                    "dropped_zero_width": normalized.dropped_zero_width_count,
                    "combining_folded": normalized.combining_folded_count,
                },
            ),
            ModuleLineageStage(
                module_name="dosage_extractor",
                status="ok",
                summary={
                    "spec_count": len(dosage_res.specs),
                    "route_hint": dosage_res.route_hint,
                    "formulations": [f.value for f in dosage_res.formulations],
                },
            ),
            ModuleLineageStage(
                module_name="lexicon_release",
                status="ok",
                summary={
                    "version_id": resolution.version_id,
                    "fingerprint": resolution.fingerprint,
                    "user_bucket": resolution.user_bucket,
                    "bucket_range": [resolution.bucket_start, resolution.bucket_end],
                    "pinned_at": resolution.pinned_at,
                    "segmentation_vocab_size": len(resolution.segmentation_vocab),
                    "vocab_isolation_mode": resolution.vocab_isolation.mode.value,
                    "vocab_isolation_rationale": resolution.vocab_isolation.rationale,
                },
            ),
            ModuleLineageStage(
                module_name="generic_expander",
                status="cache_hit" if expansion_res.cache_hit else "computed",
                summary={
                    "candidate_count": len(expansion_res.candidates),
                    "matched_ratio": round(expansion_res.matched_ratio, 4),
                    "unknown_count": len(expansion_res.unknown_terms),
                },
            ),
            ModuleLineageStage(
                module_name="rx_compliance_gate",
                status=verdict.action.value,
                summary={
                    "risk_category": verdict.risk_category,
                    "matched_rules": len(verdict.matched_rules),
                    "calibrated_confidence": round(verdict.calibration.calibrated_confidence, 4),
                },
            ),
            ModuleLineageStage(
                module_name="query_tree_builder",
                status=tree.status,
                summary={
                    "expanded_terms": tree.total_expanded_terms,
                    "truncated": tree.truncated_by_guard,
                    "repeat_guard_triggers": tree.repeat_guard_triggers,
                },
            ),
        )

        receipt = self._ledger.append_receipt(
            request_id=eff_req_id,
            user_id=user_id,
            channel=eff_channel,
            event_type=_action_to_event_type(verdict.action),
            raw_query=raw_query,
            normalized_query=normalized.normalized_text,
            lexicon_version_id=resolution.version_id,
            lexicon_fingerprint=resolution.fingerprint,
            compliance_action=verdict.action.value,
            block_notice_code=verdict.block_notice.notice_code if verdict.block_notice else "",
            confidence_score=verdict.calibration.calibrated_confidence,
            expanded_terms=expansion_res.all_expanded_terms,
            dosage_keys=tuple(s.canonical_key for s in dosage_res.specs),
            query_dsl=tree.dsl,
            lineage=lineage,
        )

        return PipelineOutcome(
            request_id=eff_req_id,
            receipt=receipt,
            query_tree=tree.to_dict(),
            compliance=verdict.to_dict(),
            dosage=dosage_res.to_dict(),
            expansion=expansion_res.to_dict(),
            lexicon=resolution.to_dict(),
            highlights=highlights,
        )

    def rollback_and_reconcile(
        self,
        *,
        channel: str,
        target_version_id: str,
        reason: str,
        operator: str = "system",
        extend_effective_to: str | None = None,
        replay_timestamp: str | None = None,
    ) -> tuple[RollbackReceipt, RollbackReconciliation]:
        """Roll back a dictionary channel, invalidate stale caches, and reconcile impacted receipts."""
        # Collect prior active fingerprints before rolling back so we can explicitly invalidate them.
        prior_specs = self.lexicon.list_versions(channel=channel)
        prior_fps = {s.version_id: s.fingerprint for s in prior_specs}

        rb_receipt = self.lexicon.rollback_channel(
            channel=channel,
            target_version_id=target_version_id,
            reason=reason,
            operator=operator,
            extend_effective_to=extend_effective_to,
        )

        evicted = 0
        for vid in rb_receipt.rolled_back_versions:
            old_fp = prior_fps.get(vid)
            if old_fp:
                evicted += self.expander.invalidate_fingerprint(old_fp)
                # Drop withdrawn fingerprint vocab snapshots so post-rollback segmentation
                # cannot reuse canary-only compound abbreviations (no residual drift).
                self._vocab_arbiter.forget_fingerprint(old_fp, channel=channel)
        old_target_fp = prior_fps.get(target_version_id)
        if old_target_fp and old_target_fp != rb_receipt.restored_fingerprint:
            evicted += self.expander.invalidate_fingerprint(old_target_fp)
        # Re-cache the restored version under its new post-rollback fingerprint.
        restored_payload = self.lexicon.get_version(target_version_id)
        self._vocab_arbiter.register_version(channel, restored_payload)

        # Inspect historical receipts served by rolled-back versions and compare against restored version.
        impacted_receipts: list[RewriteReceipt] = []
        for vid in rb_receipt.rolled_back_versions:
            impacted_receipts.extend(self._ledger.list_receipts(lexicon_version_id=vid, limit=200))

        eval_ts = replay_timestamp or restored_payload.spec.effective_from

        deltas: list[dict[str, Any]] = []
        for old_rcpt in impacted_receipts:
            new_res = self.lexicon.resolve_for_request(
                channel=channel,
                user_id=old_rcpt.user_id,
                evaluated_at=eval_ts,
            )
            # Replay with the restored version's pinned vocab, mirroring the live rewrite path.
            norm = self.tokenizer.tokenize_with_vocab(old_rcpt.raw_query, new_res.segmentation_vocab)
            dose = self.dosage.extract(norm)
            exp = self.expander.expand_for_resolution(new_res, dose.residual_terms, bypass_cache=True)
            verd = self.compliance.evaluate(
                resolution=new_res,
                normalized=norm,
                dosage=dose,
                expansion=exp,
            )
            if (
                verd.action.value != old_rcpt.compliance_action
                or set(exp.all_expanded_terms) != set(old_rcpt.expanded_terms)
            ):
                deltas.append(
                    {
                        "receipt_id": old_rcpt.receipt_id,
                        "request_id": old_rcpt.request_id,
                        "raw_query": old_rcpt.raw_query,
                        "before_version": old_rcpt.lexicon_version_id,
                        "before_action": old_rcpt.compliance_action,
                        "after_version": target_version_id,
                        "after_action": verd.action.value,
                        "before_terms": list(old_rcpt.expanded_terms),
                        "after_terms": list(exp.all_expanded_terms),
                    }
                )

        reconciliation = RollbackReconciliation(
            rollback_event_id=rb_receipt.event_id,
            channel=channel,
            rolled_back_versions=rb_receipt.rolled_back_versions,
            restored_version_id=rb_receipt.restored_version_id,
            restored_fingerprint=rb_receipt.restored_fingerprint,
            inspected_receipts=len(impacted_receipts),
            decision_deltas=tuple(deltas),
            cache_entries_invalidated=evicted,
        )
        return rb_receipt, reconciliation

    def list_receipts(
        self,
        *,
        lexicon_version_id: str | None = None,
        compliance_action: str | None = None,
        limit: int = 50,
    ) -> list[RewriteReceipt]:
        return self._ledger.list_receipts(
            lexicon_version_id=lexicon_version_id,
            compliance_action=compliance_action,
            limit=limit,
        )

    def summarize_version_lineage(self, lexicon_version_id: str) -> VersionLineageSummary:
        return self._ledger.summarize_by_version(lexicon_version_id)

    def verify_audit_chain(self) -> tuple[bool, int]:
        return self._ledger.verify_chain_integrity()
