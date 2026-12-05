"""Unicode NFKC alignment and mixed CJK/Latin/dosage tokenization (TRAP-45)."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .contracts import CharOffsetSpan, NormalizedQuery, SpanToken, TokenKind, TokenizerPolicy

ZERO_WIDTH_CODEPOINTS = frozenset({
    "\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\ufeff", "\u2060", "\u00ad",
})

# Built-in high-frequency pharmaceutical morphemes for CJK boundary splitting when
# patients omit whitespace (e.g. "芬必得布洛芬缓释胶囊300mg").
BUILTIN_PHARMA_SEGMENTS: tuple[str, ...] = (
    "对乙酰氨基酚", "阿托伐他汀钙", "苯磺酸氨氯地平", "氢溴酸右美沙芬",
    "羟氨苄青霉素", "克拉维酸钾", "阿托伐他汀", "氨氯地平", "阿莫西林",
    "阿卡波糖", "异丁苯丙酸", "右美沙芬", "扑热息痛", "缓释胶囊",
    "肠溶胶囊", "透皮贴剂", "混悬滴剂", "分散片", "缓释片", "肠溶片",
    "咀嚼片", "滴眼液", "口服液", "注射液", "混悬液", "助眠片", "退烧药",
    "软胶囊", "胶囊", "贴剂", "软膏", "颗粒", "散剂", "片剂", "滴剂",
    "布洛芬", "芬必得", "泰诺林", "必理通", "立普妥", "拜唐苹", "卡博平",
    "络活喜", "杜冷丁", "哌替啶", "三唑仑", "海乐神", "芬太尼", "多瑞吉",
    "美林", "阿乐", "止痛", "现货", "毫克", "微克", "毫升",
)

# Regex matching normalized pharmaceutical runs in priority order.
RUN_PATTERN = re.compile(
    r"(?P<dosage>\d+(?:\.\d+)?\s*(?:mg|ug|mcg|g|ml|l|iu|%|毫克|微克|克|毫升|片|粒|袋|支)"
    r"(?:\s*[/xX*]\s*\d+(?:\.\d+)?\s*(?:mg|ug|mcg|g|ml|l|iu|%|毫克|微克|克|毫升|片|粒|袋|支)?)?)"
    r"|(?P<chem>[a-z][a-z0-9]*(?:-[a-z0-9]+)+)"
    r"|(?P<latin>[a-z]{2,}(?:\d+)?)"
    r"|(?P<num>\d+(?:\.\d+)?)"
    r"|(?P<cjk>[\u4e00-\u9fff]+)"
)


def is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF


def is_emoji_or_symbol(ch: str) -> bool:
    cat = unicodedata.category(ch)
    if cat in ("So", "Sk", "Cs"):
        return True
    code = ord(ch)
    return code >= 0x1F000


def normalize_with_offsets(
    raw_query: str,
    policy: TokenizerPolicy,
) -> tuple[str, tuple[CharOffsetSpan, ...], int, int, int]:
    """Apply NFKC normalization while tracking exact (orig_start, orig_end) per output char.

    Handles compatibility expansions (e.g. '㎎' -> 'mg', 1 -> 2 chars), combining
    diacritic folding (e.g. 'e\\u0301' -> 'e', 2 -> 1 chars), zero-width removal,
    and emoji replacement so every downstream token maps accurately to raw_query (TRAP-45).
    """
    out_chars: list[str] = []
    offset_map: list[CharOffsetSpan] = []
    dropped_zw = 0
    dropped_sym = 0
    combining_folded = 0

    n = len(raw_query)
    idx = 0
    while idx < n:
        ch = raw_query[idx]
        if policy.strip_zero_width and ch in ZERO_WIDTH_CODEPOINTS:
            dropped_zw += 1
            idx += 1
            continue

        # Group a base character with any trailing combining marks (category Mn/Mc)
        # so the entire cluster shares a single accurate [cluster_start, cluster_end) span.
        cluster_start = idx
        idx += 1
        while idx < n and unicodedata.category(raw_query[idx]) in ("Mn", "Mc"):
            idx += 1
        cluster_end = idx
        cluster = raw_query[cluster_start:cluster_end]

        if len(cluster) > 1:
            combining_folded += len(cluster) - 1

        # Normalize compatibility forms FIRST so CJK unit ligatures (e.g. '㎎' -> 'mg',
        # '㎖' -> 'ml', which have raw category So) expand before symbol filtering.
        nfkc = unicodedata.normalize("NFKC", cluster)
        if policy.strip_combining_marks:
            nfd = unicodedata.normalize("NFD", nfkc)
            cleaned = "".join(c for c in nfd if unicodedata.category(c) not in ("Mn", "Mc"))
            if len(cleaned) < len(nfd):
                combining_folded += len(nfd) - len(cleaned)
            nfkc = cleaned

        if not nfkc:
            continue

        for emitted in nfkc:
            if policy.strip_zero_width and emitted in ZERO_WIDTH_CODEPOINTS:
                dropped_zw += 1
                continue
            if is_emoji_or_symbol(emitted):
                dropped_sym += 1
                if out_chars and out_chars[-1] != " ":
                    out_chars.append(" ")
                    offset_map.append(CharOffsetSpan(len(offset_map), cluster_start, cluster_end, " "))
                continue
            if emitted.isspace():
                if out_chars and out_chars[-1] != " ":
                    out_chars.append(" ")
                    offset_map.append(CharOffsetSpan(len(offset_map), cluster_start, cluster_end, " "))
                continue
            if unicodedata.category(emitted).startswith("P") and emitted not in ("/", "*", ".", "-", "%"):
                dropped_sym += 1
                if out_chars and out_chars[-1] != " ":
                    out_chars.append(" ")
                    offset_map.append(CharOffsetSpan(len(offset_map), cluster_start, cluster_end, " "))
                continue
            final_ch = emitted.lower() if (policy.fold_ascii_case and emitted.isascii()) else emitted
            out_chars.append(final_ch)
            offset_map.append(CharOffsetSpan(len(offset_map), cluster_start, cluster_end, final_ch))

    while out_chars and out_chars[-1] == " ":
        out_chars.pop()
        offset_map.pop()

    return "".join(out_chars), tuple(offset_map), dropped_zw, dropped_sym, combining_folded


def _segment_cjk_run(
    run_text: str,
    run_norm_start: int,
    vocab: frozenset[str],
    max_word_len: int,
) -> list[tuple[str, int, int]]:
    """Forward maximum matching over CJK pharma morphemes preserving exact norm spans."""
    results: list[tuple[str, int, int]] = []
    pos = 0
    length = len(run_text)
    residual_start: int | None = None

    while pos < length:
        matched: str | None = None
        upper = min(max_word_len, length - pos)
        for step in range(upper, 1, -1):
            candidate = run_text[pos : pos + step]
            if candidate in vocab:
                matched = candidate
                break

        if matched is not None:
            if residual_start is not None:
                results.append(
                    (run_text[residual_start:pos], run_norm_start + residual_start, run_norm_start + pos)
                )
                residual_start = None
            results.append((matched, run_norm_start + pos, run_norm_start + pos + len(matched)))
            pos += len(matched)
        else:
            if residual_start is None:
                residual_start = pos
            pos += 1

    if residual_start is not None:
        results.append(
            (run_text[residual_start:length], run_norm_start + residual_start, run_norm_start + length)
        )
    return results


def _resolve_orig_bounds(
    offset_map: tuple[CharOffsetSpan, ...],
    norm_start: int,
    norm_end: int,
) -> tuple[int, int]:
    """Map a normalized [norm_start, norm_end) range back to exact [orig_start, orig_end)."""
    if norm_start >= norm_end or not offset_map:
        return 0, 0
    orig_start = offset_map[norm_start].orig_start
    orig_end = offset_map[norm_end - 1].orig_end
    return orig_start, orig_end


def tokenize_pharma_query(
    raw_query: str,
    policy: TokenizerPolicy,
    extra_vocab: Iterable[str] = (),
) -> NormalizedQuery:
    """Normalize and tokenize a patient search query with lossless original offset spans."""
    norm_text, offset_map, dropped_zw, dropped_sym, comb_folded = normalize_with_offsets(raw_query, policy)

    vocab_set = set(BUILTIN_PHARMA_SEGMENTS)
    for term in extra_vocab:
        cleaned = term.strip()
        if len(cleaned) >= 2 and all(is_cjk_char(c) for c in cleaned):
            vocab_set.add(cleaned)
    vocab = frozenset(vocab_set)
    max_word_len = max((len(w) for w in vocab), default=8)

    tokens: list[SpanToken] = []
    script_counts = {"cjk": 0, "latin": 0, "digit": 0, "other": 0}
    for ch in norm_text:
        if is_cjk_char(ch):
            script_counts["cjk"] += 1
        elif ch.isascii() and ch.isalpha():
            script_counts["latin"] += 1
        elif ch.isdigit():
            script_counts["digit"] += 1
        elif not ch.isspace():
            script_counts["other"] += 1

    for match in RUN_PATTERN.finditer(norm_text):
        group_name = match.lastgroup
        m_start, m_end = match.span()
        m_text = match.group(0)

        if group_name == "cjk":
            for seg_text, seg_start, seg_end in _segment_cjk_run(m_text, m_start, vocab, max_word_len):
                orig_s, orig_e = _resolve_orig_bounds(offset_map, seg_start, seg_end)
                tokens.append(
                    SpanToken(
                        text=seg_text,
                        kind=TokenKind.CJK_PHARMA,
                        norm_start=seg_start,
                        norm_end=seg_end,
                        orig_start=orig_s,
                        orig_end=orig_e,
                        raw_slice=raw_query[orig_s:orig_e],
                        position=len(tokens),
                    )
                )
        elif group_name in ("dosage", "num"):
            compact = re.sub(r"\s+", "", m_text)
            orig_s, orig_e = _resolve_orig_bounds(offset_map, m_start, m_end)
            tokens.append(
                SpanToken(
                    text=compact,
                    kind=TokenKind.NUMERIC_DOSAGE,
                    norm_start=m_start,
                    norm_end=m_end,
                    orig_start=orig_s,
                    orig_end=orig_e,
                    raw_slice=raw_query[orig_s:orig_e],
                    position=len(tokens),
                )
            )
        elif group_name == "chem":
            if not policy.preserve_hyphens_in_chemical_codes:
                m_text = m_text.replace("-", "")
            orig_s, orig_e = _resolve_orig_bounds(offset_map, m_start, m_end)
            tokens.append(
                SpanToken(
                    text=m_text,
                    kind=TokenKind.CHEMICAL_CODE,
                    norm_start=m_start,
                    norm_end=m_end,
                    orig_start=orig_s,
                    orig_end=orig_e,
                    raw_slice=raw_query[orig_s:orig_e],
                    position=len(tokens),
                )
            )
        elif group_name == "latin":
            orig_s, orig_e = _resolve_orig_bounds(offset_map, m_start, m_end)
            tokens.append(
                SpanToken(
                    text=m_text,
                    kind=TokenKind.LATIN_TERM,
                    norm_start=m_start,
                    norm_end=m_end,
                    orig_start=orig_s,
                    orig_end=orig_e,
                    raw_slice=raw_query[orig_s:orig_e],
                    position=len(tokens),
                )
            )

    return NormalizedQuery(
        raw_query=raw_query,
        normalized_text=norm_text,
        tokens=tuple(tokens),
        offset_map=offset_map,
        dropped_zero_width_count=dropped_zw,
        dropped_symbol_count=dropped_sym,
        combining_folded_count=comb_folded,
        script_counts=script_counts,
    )
