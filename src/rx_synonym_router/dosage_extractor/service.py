"""Service facade for extracting and validating pharmaceutical dosage constraints."""

from __future__ import annotations

from typing import Any

from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery

from .contracts import DosageExtractionResult, DosagePolicy, DosageSpec, FormulationClass
from .strength_parser import extract_dosage_and_formulation

EXTENDED_RELEASE_FORMS = frozenset({
    FormulationClass.SUSTAINED_RELEASE_CAPSULE,
    FormulationClass.SUSTAINED_RELEASE_TABLET,
    FormulationClass.ENTERIC_CAPSULE,
    FormulationClass.ENTERIC_TABLET,
})


class DosageExtractorService:
    """Public service exposing dosage extraction, compatibility checks, and filter clauses."""

    def __init__(self, policy: DosagePolicy | None = None) -> None:
        self.policy = policy or DosagePolicy()

    def extract(self, normalized: NormalizedQuery) -> DosageExtractionResult:
        """Extract structured strengths, formulations, and non-dosage drug terms."""
        return extract_dosage_and_formulation(normalized, self.policy)

    def compare_dosage_compatibility(
        self,
        requested: DosageSpec,
        candidate: DosageSpec,
        *,
        relative_tolerance: float = 0.01,
    ) -> bool:
        """Verify whether a candidate SKU dosage matches the patient's requested strength."""
        if requested.unit != candidate.unit:
            return False
        if requested.denominator_unit != candidate.denominator_unit:
            return False
        if requested.value <= 0 or candidate.value <= 0:
            return False
        diff_ratio = abs(requested.value - candidate.value) / max(requested.value, 1e-9)
        if diff_ratio > relative_tolerance:
            return False
        if requested.concentration_ratio is not None and candidate.concentration_ratio is not None:
            c_diff = abs(requested.concentration_ratio - candidate.concentration_ratio) / max(
                requested.concentration_ratio, 1e-9
            )
            if c_diff > relative_tolerance:
                return False
        return True

    def is_modified_release_conflict(
        self,
        requested_forms: tuple[FormulationClass, ...],
        candidate_form: FormulationClass,
    ) -> bool:
        """Flag safety mismatch when patient requests sustained/enteric release vs immediate release."""
        if not requested_forms:
            return False
        req_extended = any(f in EXTENDED_RELEASE_FORMS for f in requested_forms)
        cand_extended = candidate_form in EXTENDED_RELEASE_FORMS
        return req_extended != cand_extended

    def build_filter_clauses(self, result: DosageExtractionResult) -> list[dict[str, Any]]:
        """Compile extracted dosage constraints into search-index filter descriptors."""
        clauses: list[dict[str, Any]] = []
        for spec in result.specs:
            if spec.is_anomalous:
                continue
            clause: dict[str, Any] = {
                "field": f"dosage.{spec.unit.value}",
                "value": spec.value,
                "canonical_key": spec.canonical_key,
            }
            if spec.concentration_ratio is not None:
                clause["concentration_ratio"] = spec.concentration_ratio
            if spec.pack_count is not None:
                clause["pack_count"] = spec.pack_count
            clauses.append(clause)
        for form in result.formulations:
            clauses.append({"field": "formulation.class", "value": form.value})
        if result.route_hint != "unspecified":
            clauses.append({"field": "administration.route", "value": result.route_hint})
        return clauses
