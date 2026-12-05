"""Service facade for pharmaceutical query normalization and offset-aligned highlighting."""

from __future__ import annotations

from typing import Any, Iterable

from rx_synonym_router.core import QueryValidationError

from .contracts import NormalizedQuery, SpanToken, TokenizerPolicy
from .offset_normalizer import tokenize_pharma_query


class PharmaTokenizerService:
    """Public service for normalizing and segmenting patient search queries."""

    def __init__(
        self,
        policy: TokenizerPolicy | None = None,
        extra_vocab: Iterable[str] = (),
    ) -> None:
        self.policy = policy or TokenizerPolicy()
        self._extra_vocab: set[str] = set(extra_vocab)

    def register_vocab_terms(self, terms: Iterable[str]) -> int:
        """Merge additional CJK drug names into the process-wide segmentation hint set.

        Retained for backward compatibility; version-pinned rewrites should prefer
        :meth:`tokenize_with_vocab`, which never leaks one dictionary's terms into another.
        """
        before = len(self._extra_vocab)
        for term in terms:
            cleaned = term.strip()
            if len(cleaned) >= 2:
                self._extra_vocab.add(cleaned)
        return len(self._extra_vocab) - before

    def tokenize(self, raw_query: str) -> NormalizedQuery:
        """Validate, normalize (NFKC), and tokenize a raw search query."""
        if not isinstance(raw_query, str):
            raise QueryValidationError("Search query must be a string.")
        if len(raw_query) > self.policy.max_query_chars:
            raise QueryValidationError(
                f"Query length {len(raw_query)} exceeds limit {self.policy.max_query_chars}.",
                details={"length": len(raw_query), "limit": self.policy.max_query_chars},
            )
        return tokenize_pharma_query(raw_query, self.policy, self._extra_vocab)

    def tokenize_with_vocab(self, raw_query: str, version_vocab: Iterable[str]) -> NormalizedQuery:
        """Tokenize using ONLY the pinned dictionary version's segmentation vocabulary.

        The process-wide ``_extra_vocab`` is deliberately ignored so a canary version's new
        compound abbreviations can never perturb baseline traffic or survive a rollback.
        Built-in high-frequency morphemes still apply (they are version-independent
        formulation/unit hints, not release content).
        """
        if not isinstance(raw_query, str):
            raise QueryValidationError("Search query must be a string.")
        if len(raw_query) > self.policy.max_query_chars:
            raise QueryValidationError(
                f"Query length {len(raw_query)} exceeds limit {self.policy.max_query_chars}.",
                details={"length": len(raw_query), "limit": self.policy.max_query_chars},
            )
        return tokenize_pharma_query(raw_query, self.policy, version_vocab)

    def tokenize_batch(self, raw_queries: Iterable[str]) -> list[NormalizedQuery]:
        """Normalize and tokenize a sequence of queries deterministically."""
        return [self.tokenize(item) for item in raw_queries]

    def verify_span_integrity(self, normalized: NormalizedQuery) -> bool:
        """Confirm every token's original slice matches raw_query[orig_start:orig_end]."""
        raw = normalized.raw_query
        for tok in normalized.tokens:
            if tok.orig_start < 0 or tok.orig_end > len(raw) or tok.orig_start >= tok.orig_end:
                return False
            if raw[tok.orig_start : tok.orig_end] != tok.raw_slice:
                return False
        return True

    def build_highlight_spans(
        self,
        normalized: NormalizedQuery,
        matched_terms: set[str],
    ) -> list[dict[str, Any]]:
        """Project matched normalized terms back onto original raw_query byte/char offsets."""
        lowered = {t.lower() for t in matched_terms}
        spans: list[dict[str, Any]] = []
        for tok in normalized.tokens:
            if tok.text.lower() in lowered:
                spans.append(
                    {
                        "term": tok.text,
                        "orig_start": tok.orig_start,
                        "orig_end": tok.orig_end,
                        "raw_excerpt": normalized.raw_query[tok.orig_start : tok.orig_end],
                    }
                )
        return spans

    def slice_original(self, normalized: NormalizedQuery, token: SpanToken) -> str:
        """Return the exact original substring corresponding to a normalized token."""
        return normalized.raw_query[token.orig_start : token.orig_end]
