"""System-adjudicated segmentation vocabulary isolation and per-version pinned vocab views.

The grayscale release entry must decide how far a new dictionary's compound abbreviations
propagate into query segmentation. Two scopes are possible:

* ``STRICT_VERSION`` — only the resolved version's terms influence segmentation. Baseline
  (non-canary) traffic keeps its historical token boundaries and a rollback reproduces the
  exact pre-canary token stream with no residual drift.
* ``SHARED_CHANNEL`` — every active version on the channel pools its terms, maximising
  baseline compound-word hit rate at the cost of canary terms perturbing baseline traffic
  and persisting after rollback.

The arbiter (``VersionVocabArbiter``) encodes the system ruling and caches the immutable CJK
vocabulary snapshot per dictionary fingerprint so a single rewrite pins one version from
tokenization through to its audit receipt.
"""

from __future__ import annotations

import threading
from typing import Iterable

from rx_synonym_router.core import QueryValidationError

from .contracts import (
    DEFAULT_VOCAB_ISOLATION_DECISION,
    CanaryResolution,
    LexiconVersionPayload,
    VocabIsolationDecision,
    VocabIsolationMode,
)


def _is_cjk_segment_term(term: str) -> bool:
    """Mirror offset_normalizer's vocab admission rule: length >= 2 and all CJK characters."""
    cleaned = term.strip()
    if len(cleaned) < 2:
        return False
    return all(0x4E00 <= ord(ch) <= 0x9FFF or 0x3400 <= ord(ch) <= 0x4DBF for ch in cleaned)


def extract_version_vocab(payload: LexiconVersionPayload) -> frozenset[str]:
    """Collect the CJK segmentation terms contributed by one dictionary version.

    Only CJK terms participate in the forward-maximum-match CJK segmentation of
    ``pharma_tokenizer.offset_normalizer``; Latin/chemical aliases never enter that set.
    """
    terms: set[str] = set()
    for pair in payload.synonym_pairs:
        for term in (pair.left, pair.right):
            if _is_cjk_segment_term(term):
                terms.add(term.strip())
    for rule in payload.compliance_rules:
        if _is_cjk_segment_term(rule.term):
            terms.add(rule.term.strip())
    return frozenset(terms)


class VersionVocabArbiter:
    """Holds the adjudicated isolation scope and builds immutable per-resolution vocab views."""

    def __init__(
        self,
        decision: VocabIsolationDecision | None = None,
        *,
        policy_mapping: dict | None = None,
    ) -> None:
        if decision is not None:
            self._decision = decision
        elif policy_mapping:
            mode = VocabIsolationMode.from_value(policy_mapping.get("vocab_isolation_mode"))
            if mode == VocabIsolationMode.SHARED_CHANNEL:
                self._decision = VocabIsolationDecision(
                    mode=mode,
                    rationale=str(
                        policy_mapping.get(
                            "vocab_isolation_rationale",
                            "Explicit SHARED_CHANNEL opt-in: pool active-version vocab to maximise "
                            "baseline compound-word hit rate; rollback drift accepted by policy.",
                        )
                    ),
                    evidence=tuple(policy_mapping.get("vocab_isolation_evidence", ())) or DEFAULT_VOCAB_ISOLATION_DECISION.evidence,
                )
            else:
                self._decision = DEFAULT_VOCAB_ISOLATION_DECISION
        else:
            self._decision = DEFAULT_VOCAB_ISOLATION_DECISION

        self._lock = threading.RLock()
        # fingerprint -> immutable CJK vocab snapshot for that exact dictionary content.
        self._version_vocab: dict[str, frozenset[str]] = {}
        # channel -> pooled union of ACTIVE version fingerprints' vocab (SHARED_CHANNEL only).
        self._channel_pool: dict[str, set[str]] = {}

    @property
    def decision(self) -> VocabIsolationDecision:
        return self._decision

    @property
    def mode(self) -> VocabIsolationMode:
        return self._decision.mode

    def register_version(self, channel: str, payload: LexiconVersionPayload) -> frozenset[str]:
        """Cache the vocab snapshot of a published version and add it to the shared pool if enabled."""
        vocab = extract_version_vocab(payload)
        fingerprint = payload.spec.fingerprint
        with self._lock:
            self._version_vocab[fingerprint] = vocab
            if self._decision.mode == VocabIsolationMode.SHARED_CHANNEL:
                self._channel_pool.setdefault(channel, set()).update(vocab)
        return vocab

    def drop_version(self, channel: str, payload: LexiconVersionPayload) -> None:
        """Remove a withdrawn/rolled-back version's fingerprint snapshot and rebuild its channel pool."""
        self.forget_fingerprint(payload.spec.fingerprint, channel=channel)

    def forget_fingerprint(self, fingerprint: str, *, channel: str | None = None) -> None:
        """Drop a cached vocab snapshot; in SHARED_CHANNEL mode rebuild the affected channel pool."""
        with self._lock:
            self._version_vocab.pop(fingerprint, None)
            if self._decision.mode == VocabIsolationMode.SHARED_CHANNEL and channel is not None:
                # Rebuild conservatively from remaining fingerprints; the registry is the source
                # of truth for which versions remain active.
                self._channel_pool[channel] = set()
                for fp, vocab in self._version_vocab.items():
                    self._channel_pool[channel].update(vocab)

    def version_vocab(self, payload: LexiconVersionPayload) -> frozenset[str]:
        """Return (compiling if needed) the immutable CJK vocab bound to one version fingerprint."""
        fp = payload.spec.fingerprint
        with self._lock:
            cached = self._version_vocab.get(fp)
            if cached is None:
                cached = extract_version_vocab(payload)
                self._version_vocab[fp] = cached
            return cached

    def resolve_vocab(self, channel: str, payload: LexiconVersionPayload) -> frozenset[str]:
        """Adjudicate which segmentation vocabulary a request resolved to ``payload`` must use."""
        if self._decision.mode == VocabIsolationMode.STRICT_VERSION:
            return self.version_vocab(payload)
        with self._lock:
            pooled = self._channel_pool.get(channel)
            if pooled is None:
                return self.version_vocab(payload)
            return frozenset(pooled)

    def attach_to_resolution(self, resolution: CanaryResolution, *, pinned_at: str) -> CanaryResolution:
        """Return a copy of the resolution carrying its pinned, adjudicated segmentation vocab."""
        if not resolution.payload:
            raise QueryValidationError("Cannot pin segmentation vocab onto a payload-less resolution.")
        vocab = self.resolve_vocab(resolution.channel, resolution.payload)
        return CanaryResolution(
            version_id=resolution.version_id,
            fingerprint=resolution.fingerprint,
            channel=resolution.channel,
            user_bucket=resolution.user_bucket,
            bucket_start=resolution.bucket_start,
            bucket_end=resolution.bucket_end,
            evaluated_at=resolution.evaluated_at,
            payload=resolution.payload,
            segmentation_vocab=vocab,
            vocab_isolation=self._decision,
            pinned_at=pinned_at,
        )

    def known_fingerprints(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._version_vocab))

    def vocab_terms(self, terms: Iterable[str]) -> frozenset[str]:
        """Filter an arbitrary term stream down to admissible CJK segmentation terms."""
        return frozenset(term.strip() for term in terms if _is_cjk_segment_term(term))
