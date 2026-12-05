"""Public contracts for extracted dosage specifications and formulation constraints."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class DosageUnit(str, Enum):
    """Canonical physical measurement dimension."""

    MILLIGRAM = "mg"
    MILLILITER = "ml"
    INTERNATIONAL_UNIT = "iu"
    PERCENT = "pct"
    COUNT = "count"


class FormulationClass(str, Enum):
    """Standardized pharmaceutical dosage form taxonomy."""

    SUSTAINED_RELEASE_CAPSULE = "sustained_release_capsule"
    ENTERIC_CAPSULE = "enteric_capsule"
    CAPSULE = "capsule"
    SUSTAINED_RELEASE_TABLET = "sustained_release_tablet"
    ENTERIC_TABLET = "enteric_tablet"
    DISPERSIBLE_TABLET = "dispersible_tablet"
    TABLET = "tablet"
    SUSPENSION_DROPS = "suspension_drops"
    SUSPENSION = "suspension"
    ORAL_SOLUTION = "oral_solution"
    INJECTION = "injection"
    TRANSDERMAL_PATCH = "transdermal_patch"
    OINTMENT = "ointment"
    EYE_DROPS = "eye_drops"
    GRANULE = "granule"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DosagePolicy:
    """Validation limits for dosage parsing."""

    max_single_mg: float = 50000.0
    allow_compound_ratios: bool = True
    strict_unit_matching: bool = True

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "DosagePolicy":
        if not raw:
            return cls()
        return cls(
            max_single_mg=float(raw.get("max_single_mg", 50000.0)),
            allow_compound_ratios=bool(raw.get("allow_compound_ratios", True)),
            strict_unit_matching=bool(raw.get("strict_unit_matching", True)),
        )


@dataclass(frozen=True)
class DosageSpec:
    """Normalized physical strength or volume constraint extracted from a query."""

    raw_text: str
    value: float
    unit: DosageUnit
    denominator_value: float | None = None
    denominator_unit: DosageUnit | None = None
    pack_count: int | None = None
    pack_unit: str | None = None
    orig_start: int = 0
    orig_end: int = 0
    is_anomalous: bool = False

    @property
    def concentration_ratio(self) -> float | None:
        if self.denominator_value and self.denominator_value > 0:
            return round(self.value / self.denominator_value, 6)
        return None

    @property
    def canonical_key(self) -> str:
        base = f"{self.value:g}{self.unit.value}"
        if self.denominator_value is not None and self.denominator_unit is not None:
            base = f"{base}/{self.denominator_value:g}{self.denominator_unit.value}"
        if self.pack_count is not None:
            base = f"{base}*{self.pack_count}"
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_text": self.raw_text,
            "value": self.value,
            "unit": self.unit.value,
            "denominator_value": self.denominator_value,
            "denominator_unit": self.denominator_unit.value if self.denominator_unit else None,
            "concentration_ratio": self.concentration_ratio,
            "pack_count": self.pack_count,
            "pack_unit": self.pack_unit,
            "canonical_key": self.canonical_key,
            "orig_span": [self.orig_start, self.orig_end],
            "is_anomalous": self.is_anomalous,
        }


@dataclass(frozen=True)
class DosageExtractionResult:
    """Structured dosage specs, formulation tags, route hints, and non-dosage drug terms."""

    specs: tuple[DosageSpec, ...]
    formulations: tuple[FormulationClass, ...]
    route_hint: str
    residual_terms: tuple[str, ...]
    consumed_positions: frozenset[int] = field(default_factory=frozenset)
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "specs": [spec.to_dict() for spec in self.specs],
            "formulations": [f.value for f in self.formulations],
            "route_hint": self.route_hint,
            "residual_terms": list(self.residual_terms),
            "warnings": list(self.warnings),
        }
