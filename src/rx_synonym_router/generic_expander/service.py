"""Service facade for order-independent generic synonym expansion and cache lifecycle."""

from __future__ import annotations

from typing import Iterable

from rx_synonym_router.lexicon_release.contracts import (
    CanaryResolution,
    LexiconVersionPayload,
    SynonymPairRecord,
)
from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery

from .canonical_union import (
    EquivalenceGraphIndex,
    FingerprintScopedCache,
    build_canonical_groups,
    compile_lexicon_index,
)
from .contracts import (
    CanonicalGenericGroup,
    ExpanderCacheStats,
    ExpanderPolicy,
    ExpansionCandidate,
    ExpansionResult,
)


class GenericExpanderService:
    """Public service resolving patient search terms to canonical generic groups."""

    def __init__(self, policy: ExpanderPolicy | None = None) -> None:
        self.policy = policy or ExpanderPolicy()
        self._cache = FingerprintScopedCache(capacity=self.policy.cache_capacity)
        self._indexes: dict[str, EquivalenceGraphIndex] = {}

    def _get_or_compile_index(self, payload: LexiconVersionPayload) -> EquivalenceGraphIndex:
        fp = payload.spec.fingerprint
        index = self._indexes.get(fp)
        if index is None:
            index = compile_lexicon_index(payload)
            self._indexes[fp] = index
            # Keep compiled index map bounded alongside cache capacity.
            if len(self._indexes) > 32:
                oldest = next(iter(self._indexes))
                if oldest != fp:
                    del self._indexes[oldest]
        return index

    def canonicalize_pairs(
        self,
        pairs: Iterable[SynonymPairRecord],
        prioritized_terms: frozenset[str] = frozenset(),
    ) -> tuple[CanonicalGenericGroup, ...]:
        """Expose order-independent equivalence class construction directly (TRAP-22)."""
        return build_canonical_groups(pairs, prioritized_terms=prioritized_terms)

    def expand_for_resolution(
        self,
        resolution: CanaryResolution,
        terms: Iterable[str],
        *,
        bypass_cache: bool = False,
    ) -> ExpansionResult:
        """Expand query terms using the resolved dictionary version with fingerprint cache isolation (TRAP-54)."""
        channel = resolution.channel
        fp = resolution.fingerprint
        version_id = resolution.version_id

        # Automatically purge stale entries when a channel's active fingerprint switches (publish/rollback).
        if not bypass_cache:
            self._cache.ensure_channel_fingerprint(channel, fp)

        cleaned_terms = tuple(t.strip() for t in terms if t and t.strip())
        cached = None if bypass_cache else self._cache.get(channel, fp, cleaned_terms)
        if isinstance(cached, ExpansionResult):
            return ExpansionResult(
                version_id=cached.version_id,
                lexicon_fingerprint=cached.lexicon_fingerprint,
                candidates=cached.candidates,
                unknown_terms=cached.unknown_terms,
                cache_hit=True,
                matched_ratio=cached.matched_ratio,
                all_expanded_terms=cached.all_expanded_terms,
            )

        index = self._get_or_compile_index(resolution.payload)
        candidates: list[ExpansionCandidate] = []
        unknown_terms: list[str] = []
        expanded_bag: list[str] = []
        seen_expanded: set[str] = set()

        for term in cleaned_terms:
            group = index.lookup(term)
            if group is None:
                unknown_terms.append(term)
                continue
            aliases = tuple(
                m for m in group.members if m != group.canonical_generic
            )[: self.policy.max_aliases_per_group]
            confidence = 1.0 if term.lower() == group.canonical_generic.lower() else 0.94
            candidates.append(
                ExpansionCandidate(
                    source_term=term,
                    canonical_generic=group.canonical_generic,
                    group_id=group.group_id,
                    aliases=aliases,
                    atc_code=group.atc_code,
                    otc_class=group.otc_class,
                    match_confidence=confidence,
                )
            )
            for expanded in (group.canonical_generic, *aliases):
                if expanded not in seen_expanded:
                    seen_expanded.add(expanded)
                    expanded_bag.append(expanded)

        denom = max(len(cleaned_terms), 1)
        matched_ratio = len(candidates) / denom
        result = ExpansionResult(
            version_id=version_id,
            lexicon_fingerprint=fp,
            candidates=tuple(candidates),
            unknown_terms=tuple(unknown_terms),
            cache_hit=False,
            matched_ratio=matched_ratio,
            all_expanded_terms=tuple(expanded_bag),
        )
        if not bypass_cache:
            self._cache.put(channel, fp, cleaned_terms, result)
        return result

    def expand_normalized_query(
        self,
        resolution: CanaryResolution,
        normalized: NormalizedQuery,
    ) -> ExpansionResult:
        """Convenience wrapper expanding all surface token texts of a NormalizedQuery."""
        return self.expand_for_resolution(resolution, normalized.token_texts)

    def invalidate_fingerprint(self, fingerprint: str) -> int:
        """Explicitly drop compiled index and cached results for a superseded fingerprint."""
        self._indexes.pop(fingerprint, None)
        return self._cache.invalidate_fingerprint(fingerprint)

    def cache_stats(self) -> ExpanderCacheStats:
        """Return live cache hit/miss/invalidation metrics."""
        return ExpanderCacheStats(
            entries=self._cache.size,
            capacity=self._cache.capacity,
            hits=self._cache.hits,
            misses=self._cache.misses,
            invalidations=self._cache.invalidations,
            active_fingerprints=self._cache.active_fingerprints,
        )
