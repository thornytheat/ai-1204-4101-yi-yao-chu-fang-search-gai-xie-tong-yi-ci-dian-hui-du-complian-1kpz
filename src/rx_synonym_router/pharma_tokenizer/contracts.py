"""Public contracts for pharmaceutical query normalization and offset-aligned tokenization."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TokenKind(str, Enum):
    """Semantic surface category of an extracted query token."""

    CJK_PHARMA = "cjk_pharma"
    LATIN_TERM = "latin_term"
    NUMERIC_DOSAGE = "numeric_dosage"
    CHEMICAL_CODE = "chemical_code"
    SYMBOL_NOISE = "symbol_noise"


@dataclass(frozen=True)
class TokenizerPolicy:
    """Configuration controlling NFKC normalization, stripping, and boundary splitting."""

    max_query_chars: int = 256
    strip_zero_width: bool = True
    fold_ascii_case: bool = True
    preserve_hyphens_in_chemical_codes: bool = True
    strip_combining_marks: bool = True

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "TokenizerPolicy":
        if not raw:
            return cls()
        return cls(
            max_query_chars=int(raw.get("max_query_chars", 256)),
            strip_zero_width=bool(raw.get("strip_zero_width", True)),
            fold_ascii_case=bool(raw.get("fold_ascii_case", True)),
            preserve_hyphens_in_chemical_codes=bool(raw.get("preserve_hyphens_in_chemical_codes", True)),
            strip_combining_marks=bool(raw.get("strip_combining_marks", True)),
        )


@dataclass(frozen=True)
class CharOffsetSpan:
    """Mapping of a single normalized character index back to its original UTF-32 codepoint slice."""

    norm_index: int
    orig_start: int
    orig_end: int
    norm_char: str


@dataclass(frozen=True)
class SpanToken:
    """Token with exact normalized and raw-string character spans (TRAP-45)."""

    text: str
    kind: TokenKind
    norm_start: int
    norm_end: int
    orig_start: int
    orig_end: int
    raw_slice: str
    position: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "kind": self.kind.value,
            "norm_span": [self.norm_start, self.norm_end],
            "orig_span": [self.orig_start, self.orig_end],
            "raw_slice": self.raw_slice,
            "position": self.position,
        }


@dataclass(frozen=True)
class NormalizedQuery:
    """Complete result of NFKC alignment and pharmaceutical surface tokenization."""

    raw_query: str
    normalized_text: str
    tokens: tuple[SpanToken, ...]
    offset_map: tuple[CharOffsetSpan, ...]
    dropped_zero_width_count: int = 0
    dropped_symbol_count: int = 0
    combining_folded_count: int = 0
    script_counts: dict[str, int] = field(default_factory=dict)

    @property
    def token_texts(self) -> tuple[str, ...]:
        return tuple(tok.text for tok in self.tokens)

    @property
    def symbol_ratio(self) -> float:
        total = max(len(self.raw_query), 1)
        return round(self.dropped_symbol_count / total, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_text": self.normalized_text,
            "tokens": [tok.to_dict() for tok in self.tokens],
            "dropped_zero_width_count": self.dropped_zero_width_count,
            "dropped_symbol_count": self.dropped_symbol_count,
            "combining_folded_count": self.combining_folded_count,
            "script_counts": dict(self.script_counts),
            "symbol_ratio": self.symbol_ratio,
        }
