"""Strength/unit normalization, compound ratio parser, and formulation classifier."""

from __future__ import annotations

import re

from rx_synonym_router.pharma_tokenizer.contracts import NormalizedQuery, SpanToken, TokenKind

from .contracts import (
    DosageExtractionResult,
    DosagePolicy,
    DosageSpec,
    DosageUnit,
    FormulationClass,
)

# Unit conversion table mapping surface unit token -> (canonical DosageUnit, scale multiplier).
UNIT_CONVERSION: dict[str, tuple[DosageUnit, float]] = {
    "mg": (DosageUnit.MILLIGRAM, 1.0),
    "毫克": (DosageUnit.MILLIGRAM, 1.0),
    "g": (DosageUnit.MILLIGRAM, 1000.0),
    "克": (DosageUnit.MILLIGRAM, 1000.0),
    "ug": (DosageUnit.MILLIGRAM, 0.001),
    "mcg": (DosageUnit.MILLIGRAM, 0.001),
    "微克": (DosageUnit.MILLIGRAM, 0.001),
    "ml": (DosageUnit.MILLILITER, 1.0),
    "毫升": (DosageUnit.MILLILITER, 1.0),
    "l": (DosageUnit.MILLILITER, 1000.0),
    "iu": (DosageUnit.INTERNATIONAL_UNIT, 1.0),
    "%": (DosageUnit.PERCENT, 1.0),
    "片": (DosageUnit.COUNT, 1.0),
    "粒": (DosageUnit.COUNT, 1.0),
    "袋": (DosageUnit.COUNT, 1.0),
    "支": (DosageUnit.COUNT, 1.0),
}

PACK_UNIT_SET = frozenset({"片", "粒", "袋", "支", "贴", "瓶", "盒"})

FORMULATION_RULES: tuple[tuple[str, FormulationClass, str], ...] = (
    ("缓释胶囊", FormulationClass.SUSTAINED_RELEASE_CAPSULE, "oral_extended"),
    ("肠溶胶囊", FormulationClass.ENTERIC_CAPSULE, "oral_enteric"),
    ("软胶囊", FormulationClass.CAPSULE, "oral"),
    ("胶囊", FormulationClass.CAPSULE, "oral"),
    ("缓释片", FormulationClass.SUSTAINED_RELEASE_TABLET, "oral_extended"),
    ("缓释", FormulationClass.SUSTAINED_RELEASE_TABLET, "oral_extended"),
    ("肠溶片", FormulationClass.ENTERIC_TABLET, "oral_enteric"),
    ("分散片", FormulationClass.DISPERSIBLE_TABLET, "oral"),
    ("咀嚼片", FormulationClass.TABLET, "oral"),
    ("助眠片", FormulationClass.TABLET, "oral"),
    ("片剂", FormulationClass.TABLET, "oral"),
    ("片", FormulationClass.TABLET, "oral"),
    ("混悬滴剂", FormulationClass.SUSPENSION_DROPS, "oral_pediatric"),
    ("混悬液", FormulationClass.SUSPENSION, "oral_liquid"),
    ("口服液", FormulationClass.ORAL_SOLUTION, "oral_liquid"),
    ("滴剂", FormulationClass.SUSPENSION_DROPS, "oral_pediatric"),
    ("注射液", FormulationClass.INJECTION, "parenteral_injection"),
    ("透皮贴剂", FormulationClass.TRANSDERMAL_PATCH, "transdermal"),
    ("贴剂", FormulationClass.TRANSDERMAL_PATCH, "transdermal"),
    ("软膏", FormulationClass.OINTMENT, "topical"),
    ("滴眼液", FormulationClass.EYE_DROPS, "ophthalmic"),
    ("颗粒", FormulationClass.GRANULE, "oral"),
)

COMPOUND_RATIO_RE = re.compile(
    r"^(?P<v1>\d+(?:\.\d+)?)(?P<u1>mg|ug|mcg|g|ml|l|iu|%|毫克|微克|克|毫升)"
    r"/(?P<v2>\d+(?:\.\d+)?)(?P<u2>mg|ug|mcg|g|ml|l|iu|毫克|微克|克|毫升)$"
)

PACK_COMPOUND_RE = re.compile(
    r"^(?P<v1>\d+(?:\.\d+)?)(?P<u1>mg|ug|mcg|g|ml|l|iu|%|毫克|微克|克|毫升)"
    r"[*xX](?P<cnt>\d+)(?P<pu>片|粒|袋|支|贴|瓶|盒)?$"
)

SINGLE_STRENGTH_RE = re.compile(
    r"^(?P<v1>\d+(?:\.\d+)?)(?P<u1>mg|ug|mcg|g|ml|l|iu|%|毫克|微克|克|毫升|片|粒|袋|支)$"
)

BARE_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")


def _convert_unit(raw_val: str, raw_unit: str) -> tuple[float, DosageUnit]:
    unit, scale = UNIT_CONVERSION[raw_unit.lower()]
    return round(float(raw_val) * scale, 6), unit


def _parse_single_token(
    token: SpanToken,
    next_token: SpanToken | None,
    policy: DosagePolicy,
) -> tuple[DosageSpec | None, bool, str | None]:
    """Parse a numeric_dosage token (optionally consuming an adjacent unit token).

    Returns (spec_or_none, consumed_next_token, warning_or_none).
    """
    text = token.text.lower()

    ratio_match = COMPOUND_RATIO_RE.match(text)
    if ratio_match and policy.allow_compound_ratios:
        v1, u1 = _convert_unit(ratio_match.group("v1"), ratio_match.group("u1"))
        v2, u2 = _convert_unit(ratio_match.group("v2"), ratio_match.group("u2"))
        anomalous = (u1 == DosageUnit.MILLIGRAM and v1 > policy.max_single_mg) or v2 <= 0
        warn = f"anomalous_dosage:{token.text}" if anomalous else None
        return (
            DosageSpec(
                raw_text=token.raw_slice,
                value=v1,
                unit=u1,
                denominator_value=v2,
                denominator_unit=u2,
                orig_start=token.orig_start,
                orig_end=token.orig_end,
                is_anomalous=anomalous,
            ),
            False,
            warn,
        )

    pack_match = PACK_COMPOUND_RE.match(text)
    if pack_match:
        v1, u1 = _convert_unit(pack_match.group("v1"), pack_match.group("u1"))
        cnt = int(pack_match.group("cnt"))
        anomalous = (u1 == DosageUnit.MILLIGRAM and v1 > policy.max_single_mg) or cnt <= 0
        warn = f"anomalous_dosage:{token.text}" if anomalous else None
        return (
            DosageSpec(
                raw_text=token.raw_slice,
                value=v1,
                unit=u1,
                pack_count=cnt,
                pack_unit=pack_match.group("pu") or "unit",
                orig_start=token.orig_start,
                orig_end=token.orig_end,
                is_anomalous=anomalous,
            ),
            False,
            warn,
        )

    single_match = SINGLE_STRENGTH_RE.match(text)
    if single_match:
        v1, u1 = _convert_unit(single_match.group("v1"), single_match.group("u1"))
        anomalous = u1 == DosageUnit.MILLIGRAM and v1 > policy.max_single_mg
        warn = f"anomalous_dosage:{token.text}" if anomalous else None
        return (
            DosageSpec(
                raw_text=token.raw_slice,
                value=v1,
                unit=u1,
                orig_start=token.orig_start,
                orig_end=token.orig_end,
                is_anomalous=anomalous,
            ),
            False,
            warn,
        )

    if BARE_NUMBER_RE.match(text) and next_token is not None:
        nxt = next_token.text.lower()
        if nxt in UNIT_CONVERSION:
            v1, u1 = _convert_unit(text, nxt)
            anomalous = u1 == DosageUnit.MILLIGRAM and v1 > policy.max_single_mg
            warn = f"anomalous_dosage:{token.text}{next_token.text}" if anomalous else None
            return (
                DosageSpec(
                    raw_text=f"{token.raw_slice}{next_token.raw_slice}",
                    value=v1,
                    unit=u1,
                    orig_start=token.orig_start,
                    orig_end=next_token.orig_end,
                    is_anomalous=anomalous,
                ),
                True,
                warn,
            )

    return None, False, None


def extract_dosage_and_formulation(
    normalized: NormalizedQuery,
    policy: DosagePolicy,
) -> DosageExtractionResult:
    """Extract normalized dosage specs, formulation taxonomy, route hints, and residual terms."""
    tokens = normalized.tokens
    specs: list[DosageSpec] = []
    formulations: list[FormulationClass] = []
    route_hints: list[str] = []
    consumed: set[int] = set()
    warnings: list[str] = []

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None

        if tok.kind == TokenKind.NUMERIC_DOSAGE:
            spec, took_next, warn = _parse_single_token(tok, nxt, policy)
            if warn:
                warnings.append(warn)
            if spec is not None:
                specs.append(spec)
                consumed.add(tok.position)
                if took_next and nxt is not None:
                    consumed.add(nxt.position)
                    idx += 2
                    continue
                idx += 1
                continue

        # Check formulation match against CJK tokens.
        matched_form = None
        if tok.kind == TokenKind.CJK_PHARMA:
            for suffix, form_cls, route in FORMULATION_RULES:
                if tok.text == suffix:
                    matched_form = (form_cls, route)
                    break
            if matched_form is not None:
                form_cls, route = matched_form
                if form_cls not in formulations:
                    formulations.append(form_cls)
                if route not in route_hints:
                    route_hints.append(route)
                consumed.add(tok.position)
                idx += 1
                continue
            # Also detect trailing formulation morpheme attached to a drug token (e.g. "阿托伐他汀钙片").
            for suffix, form_cls, route in FORMULATION_RULES:
                if len(tok.text) > len(suffix) and tok.text.endswith(suffix):
                    if form_cls not in formulations:
                        formulations.append(form_cls)
                    if route not in route_hints:
                        route_hints.append(route)
                    break

        idx += 1

    residual_terms: list[str] = []
    for tok in tokens:
        if tok.position in consumed:
            continue
        cleaned = tok.text
        if tok.kind == TokenKind.CJK_PHARMA:
            for suffix, _, _ in FORMULATION_RULES:
                if len(cleaned) > len(suffix) + 1 and cleaned.endswith(suffix):
                    cleaned = cleaned[: -len(suffix)]
                    break
        if cleaned and cleaned not in PACK_UNIT_SET:
            residual_terms.append(cleaned)

    # Prioritize parenteral / transdermal / ophthalmic routes over generic oral when present.
    route_priority = {
        "parenteral_injection": 5,
        "transdermal": 4,
        "ophthalmic": 3,
        "topical": 2,
        "oral_pediatric": 2,
        "oral_extended": 2,
        "oral_enteric": 2,
        "oral_liquid": 1,
        "oral": 1,
    }
    if route_hints:
        route_hints.sort(key=lambda r: (-route_priority.get(r, 0), r))
        primary_route = route_hints[0]
    else:
        primary_route = "unspecified"

    return DosageExtractionResult(
        specs=tuple(specs),
        formulations=tuple(formulations),
        route_hint=primary_route,
        residual_terms=tuple(residual_terms),
        consumed_positions=frozenset(consumed),
        warnings=tuple(warnings),
    )
