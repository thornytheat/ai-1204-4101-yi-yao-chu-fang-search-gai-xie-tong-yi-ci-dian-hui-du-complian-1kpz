"""Service facade for managing dictionary release lifecycle, canary routing, and rollbacks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rx_synonym_router.core import LexiconDatabase, LexiconVersionNotFoundError

from .contracts import (
    CanaryResolution,
    ComplianceRuleRecord,
    LexiconVersionPayload,
    LexiconVersionSpec,
    RollbackReceipt,
    SynonymPairRecord,
)
from .window_registry import WindowRegistryStore, compute_user_bucket


class LexiconReleaseService:
    """Public service for publishing, resolving, and rolling back dictionary versions."""

    def __init__(self, db: LexiconDatabase) -> None:
        self._store = WindowRegistryStore(db)

    def publish_from_dict(self, raw_payload: dict[str, Any]) -> LexiconVersionPayload:
        """Validate and publish a dictionary release from a JSON-compatible mapping."""
        pairs = tuple(SynonymPairRecord.from_mapping(item) for item in raw_payload.get("synonym_pairs", []))
        rules = tuple(ComplianceRuleRecord.from_mapping(item) for item in raw_payload.get("compliance_rules", []))
        return self._store.publish(
            version_id=str(raw_payload["version_id"]),
            channel=str(raw_payload.get("channel", "app_search")),
            effective_from=str(raw_payload["effective_from"]),
            effective_to=str(raw_payload["effective_to"]),
            bucket_start=int(raw_payload.get("bucket_start", 0)),
            bucket_end=int(raw_payload.get("bucket_end", 100)),
            synonym_pairs=pairs,
            compliance_rules=rules,
            release_note=str(raw_payload.get("release_note", "")),
        )

    def publish_from_file(self, json_path: str | Path) -> LexiconVersionPayload:
        """Load a dictionary release payload from disk and publish it."""
        raw = json.loads(Path(json_path).read_text(encoding="utf-8"))
        return self.publish_from_dict(raw)

    def resolve_for_request(
        self,
        *,
        channel: str,
        user_id: str,
        evaluated_at: str,
        fallback_channel: str | None = "app_search",
    ) -> CanaryResolution:
        """Resolve active dictionary for a patient search request, optionally falling back to default channel."""
        try:
            return self._store.resolve_active(channel, user_id, evaluated_at)
        except LexiconVersionNotFoundError:
            if fallback_channel and fallback_channel != channel:
                return self._store.resolve_active(fallback_channel, user_id, evaluated_at)
            raise

    def rollback_channel(
        self,
        *,
        channel: str,
        target_version_id: str,
        reason: str,
        operator: str = "system",
        extend_effective_to: str | None = None,
    ) -> RollbackReceipt:
        """Roll back active releases on a channel and emit an atomic manifest receipt."""
        return self._store.rollback(
            channel=channel,
            target_version_id=target_version_id,
            reason=reason,
            operator=operator,
            extend_effective_to=extend_effective_to,
        )

    def get_version(self, version_id: str) -> LexiconVersionPayload:
        """Retrieve a stored dictionary version by ID."""
        return self._store.get_payload(version_id)

    def list_versions(self, channel: str | None = None) -> list[LexiconVersionSpec]:
        """List registered dictionary versions."""
        return self._store.list_versions(channel=channel)

    def list_rollback_events(self, channel: str | None = None) -> list[dict[str, Any]]:
        """List historical rollback events persisted in SQLite."""
        return self._store.list_rollbacks(channel=channel)

    def preview_user_bucket(self, channel: str, user_id: str) -> int:
        """Return the deterministic canary traffic bucket [0, 99] for a user."""
        return compute_user_bucket(channel, user_id)

    def collect_known_terms(self, version_id: str) -> set[str]:
        """Return all synonym and compliance terms present in a dictionary version."""
        payload = self._store.get_payload(version_id)
        terms: set[str] = set()
        for pair in payload.synonym_pairs:
            terms.add(pair.left)
            terms.add(pair.right)
        for rule in payload.compliance_rules:
            terms.add(rule.term)
        return terms
