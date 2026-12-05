"""Public contracts for beam rewrite guards, query AST clauses, and rewrite trees."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class QueryNodeType(str, Enum):
    """Boolean logic operator for compiled search query AST clauses."""

    MUST = "MUST"
    SHOULD = "SHOULD"
    FILTER = "FILTER"
    MUST_NOT = "MUST_NOT"


@dataclass(frozen=True)
class BeamGuardConfig:
    """Hard length, beam width, and repetition guard bounds (TRAP-49)."""

    beam_width: int = 4
    max_expanded_terms: int = 10
    max_clause_length: int = 6
    max_repeat_ngram: int = 2
    repeat_penalty: float = 0.45
    min_branch_score: float = 0.20
    boost_canonical: float = 2.0
    boost_alias: float = 1.15
    boost_dosage: float = 1.5

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "BeamGuardConfig":
        if not raw:
            return cls()
        return cls(
            beam_width=max(1, int(raw.get("beam_width", 4))),
            max_expanded_terms=max(1, int(raw.get("max_expanded_terms", 10))),
            max_clause_length=max(1, int(raw.get("max_clause_length", 6))),
            max_repeat_ngram=max(1, int(raw.get("max_repeat_ngram", 2))),
            repeat_penalty=float(raw.get("repeat_penalty", 0.45)),
            min_branch_score=float(raw.get("min_branch_score", 0.20)),
            boost_canonical=float(raw.get("boost_canonical", 2.0)),
            boost_alias=float(raw.get("boost_alias", 1.15)),
            boost_dosage=float(raw.get("boost_dosage", 1.5)),
        )


@dataclass(frozen=True)
class QueryClause:
    """Leaf clause inside a Boolean/Boosted search query AST."""

    node_type: QueryNodeType
    field: str
    value: str
    boost: float = 1.0
    source: str = "canonical"

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_type": self.node_type.value,
            "field": self.field,
            "value": self.value,
            "boost": round(self.boost, 3),
            "source": self.source,
        }


@dataclass(frozen=True)
class RewritePath:
    """Single scored beam rewrite path produced after repetition and length pruning."""

    terms: tuple[str, ...]
    score: float
    repeat_penalties_applied: int
    pruned_duplicates: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "terms": list(self.terms),
            "score": round(self.score, 4),
            "repeat_penalties_applied": self.repeat_penalties_applied,
            "pruned_duplicates": self.pruned_duplicates,
        }


@dataclass(frozen=True)
class QueryRewriteTree:
    """Version-bound Boolean/Boosted query AST ready for downstream retrieval execution."""

    status: str
    lexicon_version_id: str
    lexicon_fingerprint: str
    must_clauses: tuple[QueryClause, ...]
    should_clauses: tuple[QueryClause, ...]
    filter_clauses: tuple[QueryClause, ...]
    must_not_clauses: tuple[QueryClause, ...]
    beam_paths: tuple[RewritePath, ...]
    dsl: str
    total_expanded_terms: int
    truncated_by_guard: bool = False
    repeat_guard_triggers: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "lexicon_version_id": self.lexicon_version_id,
            "lexicon_fingerprint": self.lexicon_fingerprint,
            "must": [c.to_dict() for c in self.must_clauses],
            "should": [c.to_dict() for c in self.should_clauses],
            "filter": [c.to_dict() for c in self.filter_clauses],
            "must_not": [c.to_dict() for c in self.must_not_clauses],
            "beam_paths": [p.to_dict() for p in self.beam_paths],
            "dsl": self.dsl,
            "total_expanded_terms": self.total_expanded_terms,
            "truncated_by_guard": self.truncated_by_guard,
            "repeat_guard_triggers": self.repeat_guard_triggers,
            "metadata": dict(self.metadata),
        }
