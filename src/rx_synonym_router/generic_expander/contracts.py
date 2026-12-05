"""Public contracts for canonical generic drug groups and synonym expansion results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ExpanderPolicy:
    """Bounds for equivalence graph expansion and version-scoped cache capacity."""

    cache_capacity: int = 512
    max_aliases_per_group: int = 8
    enable_fuzzy_prefix: bool = False

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "ExpanderPolicy":
        if not raw:
            return cls()
        return cls(
            cache_capacity=int(raw.get("cache_capacity", 512)),
            max_aliases_per_group=int(raw.get("max_aliases_per_group", 8)),
            enable_fuzzy_prefix=bool(raw.get("enable_fuzzy_prefix", False)),
        )


@dataclass(frozen=True)
class CanonicalGenericGroup:
    """Order-independent equivalence class of brand, INN generic, and chemical aliases (TRAP-22)."""

    group_id: str
    canonical_generic: str
    members: tuple[str, ...]
    atc_code: str
    otc_class: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "canonical_generic": self.canonical_generic,
            "members": list(self.members),
            "atc_code": self.atc_code,
            "otc_class": self.otc_class,
        }


@dataclass(frozen=True)
class ExpansionCandidate:
    """Single matched input term resolved to its canonical generic group and aliases."""

    source_term: str
    canonical_generic: str
    group_id: str
    aliases: tuple[str, ...]
    atc_code: str
    otc_class: str
    match_confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_term": self.source_term,
            "canonical_generic": self.canonical_generic,
            "group_id": self.group_id,
            "aliases": list(self.aliases),
            "atc_code": self.atc_code,
            "otc_class": self.otc_class,
            "match_confidence": round(self.match_confidence, 4),
        }


@dataclass(frozen=True)
class ExpansionResult:
    """Version-tagged generic expansion output for a normalized query."""

    version_id: str
    lexicon_fingerprint: str
    candidates: tuple[ExpansionCandidate, ...]
    unknown_terms: tuple[str, ...]
    cache_hit: bool
    matched_ratio: float
    all_expanded_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "lexicon_fingerprint": self.lexicon_fingerprint,
            "candidates": [c.to_dict() for c in self.candidates],
            "unknown_terms": list(self.unknown_terms),
            "cache_hit": self.cache_hit,
            "matched_ratio": round(self.matched_ratio, 4),
            "all_expanded_terms": list(self.all_expanded_terms),
        }


@dataclass(frozen=True)
class ExpanderCacheStats:
    """Observability counters for fingerprint-scoped cache hits and invalidations (TRAP-54)."""

    entries: int
    capacity: int
    hits: int
    misses: int
    invalidations: int
    active_fingerprints: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": self.entries,
            "capacity": self.capacity,
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "active_fingerprints": dict(self.active_fingerprints),
        }
