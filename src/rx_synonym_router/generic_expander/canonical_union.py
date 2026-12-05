"""Order-independent Union-Find equivalence class builder and fingerprint-keyed LRU cache."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Iterable

from rx_synonym_router.lexicon_release.contracts import LexiconVersionPayload, SynonymPairRecord

from .contracts import CanonicalGenericGroup

# Strict severity ordering so component otc_class resolution is independent of edge order.
OTC_SEVERITY_ORDER: dict[str, int] = {
    "NARCOTIC": 100,
    "PSYCHOTROPIC_1": 95,
    "PSYCHOTROPIC_2": 90,
    "RX": 70,
    "OTC_A": 30,
    "OTC_B": 20,
    "UNKNOWN": 0,
}


def _normalize_term_key(term: str) -> str:
    return term.strip().lower()


def _has_cjk(term: str) -> bool:
    return any(0x4E00 <= ord(ch) <= 0x9FFF for ch in term)


class DisjointSet:
    """Path-compressing Union-Find structure for undirected synonym components."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def add(self, item: str) -> None:
        if item not in self._parent:
            self._parent[item] = item

    def find(self, item: str) -> str:
        self.add(item)
        root = item
        while self._parent[root] != root:
            root = self._parent[root]
        curr = item
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, left: str, right: str) -> None:
        ra = self.find(left)
        rb = self.find(right)
        if ra == rb:
            return
        # Deterministic lexical parent linking so internal tree shape is also reproducible.
        if ra < rb:
            self._parent[rb] = ra
        else:
            self._parent[ra] = rb

    def components(self) -> list[list[str]]:
        grouped: dict[str, list[str]] = {}
        for item in self._parent:
            root = self.find(item)
            grouped.setdefault(root, []).append(item)
        return [sorted(members) for members in grouped.values()]


class EquivalenceGraphIndex:
    """Compiled, order-independent lookup table from term key to CanonicalGenericGroup."""

    def __init__(
        self,
        version_id: str,
        fingerprint: str,
        groups: tuple[CanonicalGenericGroup, ...],
    ) -> None:
        self.version_id = version_id
        self.fingerprint = fingerprint
        self.groups = groups
        self._lookup: dict[str, CanonicalGenericGroup] = {}
        for group in groups:
            for member in group.members:
                self._lookup[_normalize_term_key(member)] = group

    def lookup(self, term: str) -> CanonicalGenericGroup | None:
        return self._lookup.get(_normalize_term_key(term))

    @property
    def known_terms(self) -> frozenset[str]:
        return frozenset(self._lookup.keys())


def build_canonical_groups(
    synonym_pairs: Iterable[SynonymPairRecord],
    prioritized_terms: frozenset[str] = frozenset(),
) -> tuple[CanonicalGenericGroup, ...]:
    """Compile synonym edges into order-independent equivalence classes (TRAP-22).

    Inserting edges in any permutation or reversing (left, right) yields the exact
    same group_id, canonical_generic, sorted members, atc_code, and otc_class.
    """
    dsu = DisjointSet()
    neighbors: dict[str, set[str]] = {}
    canonical_surface: dict[str, str] = {}
    edge_records: list[tuple[str, str, str, str]] = []

    for pair in synonym_pairs:
        lk = _normalize_term_key(pair.left)
        rk = _normalize_term_key(pair.right)
        if not lk or not rk:
            continue
        # Preserve canonical display casing deterministically (prefer shortest, then lexical).
        for key, raw in ((lk, pair.left.strip()), (rk, pair.right.strip())):
            prev = canonical_surface.get(key)
            if prev is None or (len(raw), raw) < (len(prev), prev):
                canonical_surface[key] = raw
        dsu.union(lk, rk)
        neighbors.setdefault(lk, set()).add(rk)
        neighbors.setdefault(rk, set()).add(lk)
        edge_records.append((lk, rk, pair.atc_code.strip().upper(), pair.otc_class.strip().upper()))

    prio_keys = {_normalize_term_key(t) for t in prioritized_terms}

    # Gather per-component metadata independent of edge arrival order.
    comp_atc: dict[str, set[str]] = {}
    comp_otc: dict[str, set[str]] = {}
    for lk, _rk, atc, otc in edge_records:
        root = dsu.find(lk)
        if atc:
            comp_atc.setdefault(root, set()).add(atc)
        if otc:
            comp_otc.setdefault(root, set()).add(otc)

    groups: list[CanonicalGenericGroup] = []
    for member_keys in dsu.components():
        root = dsu.find(member_keys[0])
        display_members = tuple(sorted(canonical_surface[k] for k in member_keys))
        group_id = "grp-" + hashlib.sha256("|".join(display_members).encode("utf-8")).hexdigest()[:12]

        # Select canonical generic representative using strictly order-invariant criteria:
        # (1) present in compliance-prioritized generic terms, (2) undirected graph degree,
        # (3) CJK INN name preference over ASCII brand/transliteration, (4) UTF-8 lexical order.
        def _rep_sort_key(k: str) -> tuple[int, int, int, str]:
            surface = canonical_surface[k]
            return (
                0 if k in prio_keys else 1,
                -len(neighbors.get(k, ())),
                0 if _has_cjk(surface) else 1,
                surface,
            )

        best_key = min(member_keys, key=_rep_sort_key)
        canonical_generic = canonical_surface[best_key]

        atc_set = comp_atc.get(root, set())
        atc_code = sorted(atc_set)[0] if atc_set else ""

        otc_set = comp_otc.get(root, {"UNKNOWN"})
        otc_class = max(otc_set, key=lambda c: (OTC_SEVERITY_ORDER.get(c, 0), c))

        groups.append(
            CanonicalGenericGroup(
                group_id=group_id,
                canonical_generic=canonical_generic,
                members=display_members,
                atc_code=atc_code,
                otc_class=otc_class,
            )
        )

    groups.sort(key=lambda g: (g.canonical_generic, g.group_id))
    return tuple(groups)


def compile_lexicon_index(payload: LexiconVersionPayload) -> EquivalenceGraphIndex:
    """Build an EquivalenceGraphIndex from a persisted LexiconVersionPayload."""
    rule_terms = frozenset(rule.term for rule in payload.compliance_rules)
    groups = build_canonical_groups(payload.synonym_pairs, prioritized_terms=rule_terms)
    return EquivalenceGraphIndex(
        version_id=payload.spec.version_id,
        fingerprint=payload.spec.fingerprint,
        groups=groups,
    )


class FingerprintScopedCache:
    """Bounded LRU cache that isolates and invalidates entries on lexicon fingerprint switch (TRAP-54)."""

    def __init__(self, capacity: int = 512) -> None:
        self.capacity = max(capacity, 1)
        self._store: OrderedDict[tuple[str, str, tuple[str, ...]], object] = OrderedDict()
        self._channel_fingerprints: dict[str, str] = {}
        self.hits = 0
        self.misses = 0
        self.invalidations = 0

    def ensure_channel_fingerprint(self, channel: str, fingerprint: str) -> int:
        """If the active fingerprint for a channel changed, purge stale entries immediately."""
        prev = self._channel_fingerprints.get(channel)
        if prev is not None and prev != fingerprint:
            evicted = self.invalidate_fingerprint(prev)
            self._channel_fingerprints[channel] = fingerprint
            return evicted
        self._channel_fingerprints[channel] = fingerprint
        return 0

    def invalidate_fingerprint(self, fingerprint: str) -> int:
        """Remove all cached expansion entries bound to an obsolete dictionary fingerprint."""
        stale_keys = [k for k in self._store if k[1] == fingerprint]
        for key in stale_keys:
            del self._store[key]
        if stale_keys:
            self.invalidations += len(stale_keys)
        return len(stale_keys)

    def get(self, channel: str, fingerprint: str, terms_key: tuple[str, ...]) -> object | None:
        key = (channel, fingerprint, terms_key)
        if key in self._store:
            self._store.move_to_end(key)
            self.hits += 1
            return self._store[key]
        self.misses += 1
        return None

    def put(self, channel: str, fingerprint: str, terms_key: tuple[str, ...], value: object) -> None:
        key = (channel, fingerprint, terms_key)
        self._store[key] = value
        self._store.move_to_end(key)
        while len(self._store) > self.capacity:
            self._store.popitem(last=False)

    def clear(self) -> int:
        removed = len(self._store)
        self._store.clear()
        self.invalidations += removed
        return removed

    @property
    def size(self) -> int:
        return len(self._store)

    @property
    def active_fingerprints(self) -> dict[str, str]:
        return dict(self._channel_fingerprints)
