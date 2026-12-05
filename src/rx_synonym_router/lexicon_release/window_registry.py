"""Half-open interval overlap validator, canary bucketing, and SQLite WAL registry (TRAP-25)."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from typing import Any

from rx_synonym_router.core import (
    LexiconDatabase,
    LexiconOverlapError,
    LexiconVersionNotFoundError,
    QueryValidationError,
    compute_payload_digest,
    now_utc_iso,
    parse_utc_iso,
)

from .contracts import (
    CanaryResolution,
    ComplianceRuleRecord,
    LexiconVersionPayload,
    LexiconVersionSpec,
    ReleaseStatus,
    RollbackReceipt,
    SynonymPairRecord,
)


def compute_user_bucket(channel: str, user_id: str) -> int:
    """Deterministically hash (channel, user_id) into a traffic bucket in [0, 99]."""
    digest = hashlib.sha256(f"{channel.strip()}::{user_id.strip()}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 100


def half_open_time_overlaps(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    """Return True iff half-open UTC intervals [start_a, end_a) and [start_b, end_b) intersect.

    Adjacent boundaries (end_a == start_b or end_b == start_a) are disjoint and valid (TRAP-25).
    """
    a0, a1 = parse_utc_iso(start_a), parse_utc_iso(end_a)
    b0, b1 = parse_utc_iso(start_b), parse_utc_iso(end_b)
    return a0 < b1 and b0 < a1


def half_open_bucket_overlaps(b_start_a: int, b_end_a: int, b_start_b: int, b_end_b: int) -> bool:
    """Return True iff half-open canary bucket ranges [b_start_a, b_end_a) and [b_start_b, b_end_b) intersect."""
    return b_start_a < b_end_b and b_start_b < b_end_a


def compute_version_fingerprint(
    version_id: str,
    channel: str,
    effective_from: str,
    effective_to: str,
    bucket_start: int,
    bucket_end: int,
    synonym_pairs: tuple[SynonymPairRecord, ...],
    compliance_rules: tuple[ComplianceRuleRecord, ...],
    salt: str = "",
) -> str:
    """Build an order-independent fingerprint over dictionary content and activation window."""
    canonical_pairs = sorted(
        (min(p.left, p.right), max(p.left, p.right), p.atc_code, p.otc_class)
        for p in synonym_pairs
    )
    canonical_rules = sorted(
        (r.rule_id, r.term, r.action, r.risk_category, r.priority, r.notice_code)
        for r in compliance_rules
    )
    payload = {
        "version_id": version_id,
        "channel": channel,
        "effective_from": effective_from,
        "effective_to": effective_to,
        "bucket_start": bucket_start,
        "bucket_end": bucket_end,
        "pairs": canonical_pairs,
        "rules": canonical_rules,
        "salt": salt,
    }
    return compute_payload_digest(payload)[:24]


def validate_release_bounds(
    version_id: str,
    channel: str,
    effective_from: str,
    effective_to: str,
    bucket_start: int,
    bucket_end: int,
) -> None:
    """Enforce well-formed version metadata before touching SQLite."""
    if not version_id.strip() or not channel.strip():
        raise QueryValidationError("version_id and channel must be non-empty.")
    dt_start = parse_utc_iso(effective_from)
    dt_end = parse_utc_iso(effective_to)
    if dt_start >= dt_end:
        raise QueryValidationError(
            f"effective_from ({effective_from}) must be strictly earlier than effective_to ({effective_to})."
        )
    if not (0 <= bucket_start < bucket_end <= 100):
        raise QueryValidationError(
            f"Canary bucket range [{bucket_start}, {bucket_end}) must satisfy 0 <= start < end <= 100."
        )


def _row_to_spec(row: sqlite3.Row) -> LexiconVersionSpec:
    return LexiconVersionSpec(
        version_id=str(row["version_id"]),
        channel=str(row["channel"]),
        status=ReleaseStatus(str(row["status"])),
        effective_from=str(row["effective_from"]),
        effective_to=str(row["effective_to"]),
        bucket_start=int(row["bucket_start"]),
        bucket_end=int(row["bucket_end"]),
        fingerprint=str(row["fingerprint"]),
        release_note=str(row["release_note"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _load_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> LexiconVersionPayload:
    spec = _row_to_spec(row)
    pair_rows = conn.execute(
        """
        SELECT left_term, right_term, atc_code, otc_class
        FROM lexicon_synonym_pairs
        WHERE version_id = ?
        ORDER BY id ASC
        """,
        (spec.version_id,),
    ).fetchall()
    rule_rows = conn.execute(
        """
        SELECT rule_id, term, action, risk_category, priority, notice_code, reason
        FROM lexicon_compliance_rules
        WHERE version_id = ?
        ORDER BY priority DESC, rule_id ASC
        """,
        (spec.version_id,),
    ).fetchall()

    pairs = tuple(
        SynonymPairRecord(
            left=str(r["left_term"]),
            right=str(r["right_term"]),
            atc_code=str(r["atc_code"]),
            otc_class=str(r["otc_class"]),
        )
        for r in pair_rows
    )
    rules = tuple(
        ComplianceRuleRecord(
            rule_id=str(r["rule_id"]),
            term=str(r["term"]),
            action=str(r["action"]),
            risk_category=str(r["risk_category"]),
            priority=int(r["priority"]),
            notice_code=str(r["notice_code"]),
            reason=str(r["reason"]),
        )
        for r in rule_rows
    )
    return LexiconVersionPayload(spec=spec, synonym_pairs=pairs, compliance_rules=rules)


class WindowRegistryStore:
    """SQLite WAL backing store implementing overlap checks, canary resolution, and rollback."""

    def __init__(self, db: LexiconDatabase) -> None:
        self.db = db

    def publish(
        self,
        *,
        version_id: str,
        channel: str,
        effective_from: str,
        effective_to: str,
        bucket_start: int,
        bucket_end: int,
        synonym_pairs: tuple[SynonymPairRecord, ...],
        compliance_rules: tuple[ComplianceRuleRecord, ...],
        release_note: str = "",
    ) -> LexiconVersionPayload:
        """Persist a new ACTIVE dictionary version after checking 2D (time x bucket) overlaps (TRAP-25)."""
        validate_release_bounds(version_id, channel, effective_from, effective_to, bucket_start, bucket_end)
        now = now_utc_iso()
        fp = compute_version_fingerprint(
            version_id, channel, effective_from, effective_to, bucket_start, bucket_end,
            synonym_pairs, compliance_rules,
        )

        with self.db.transaction() as conn:
            existing_same = conn.execute(
                "SELECT version_id FROM lexicon_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if existing_same is not None:
                raise LexiconOverlapError(
                    f"Dictionary version '{version_id}' already exists.",
                    details={"conflicting_version_id": version_id},
                )

            active_rows = conn.execute(
                """
                SELECT version_id, effective_from, effective_to, bucket_start, bucket_end
                FROM lexicon_versions
                WHERE channel = ? AND status = ?
                """,
                (channel, ReleaseStatus.ACTIVE.value),
            ).fetchall()

            for active in active_rows:
                time_hit = half_open_time_overlaps(
                    effective_from, effective_to,
                    str(active["effective_from"]), str(active["effective_to"]),
                )
                bucket_hit = half_open_bucket_overlaps(
                    bucket_start, bucket_end,
                    int(active["bucket_start"]), int(active["bucket_end"]),
                )
                if time_hit and bucket_hit:
                    raise LexiconOverlapError(
                        f"Release '{version_id}' overlaps active version '{active['version_id']}' "
                        f"on channel '{channel}' (window [{effective_from}, {effective_to}) vs "
                        f"[{active['effective_from']}, {active['effective_to']}), "
                        f"buckets [{bucket_start}, {bucket_end}) vs "
                        f"[{active['bucket_start']}, {active['bucket_end']})).",
                        details={
                            "channel": channel,
                            "candidate_version_id": version_id,
                            "conflicting_version_id": str(active["version_id"]),
                        },
                    )

            conn.execute(
                """
                INSERT INTO lexicon_versions (
                    version_id, channel, status, effective_from, effective_to,
                    bucket_start, bucket_end, fingerprint, release_note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id, channel, ReleaseStatus.ACTIVE.value,
                    effective_from, effective_to, bucket_start, bucket_end,
                    fp, release_note, now, now,
                ),
            )
            conn.executemany(
                """
                INSERT INTO lexicon_synonym_pairs (version_id, left_term, right_term, atc_code, otc_class)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(version_id, p.left, p.right, p.atc_code, p.otc_class) for p in synonym_pairs],
            )
            conn.executemany(
                """
                INSERT INTO lexicon_compliance_rules (
                    version_id, rule_id, term, action, risk_category, priority, notice_code, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (version_id, r.rule_id, r.term, r.action, r.risk_category, r.priority, r.notice_code, r.reason)
                    for r in compliance_rules
                ],
            )
            row = conn.execute(
                "SELECT * FROM lexicon_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            payload = _load_payload(conn, row)

        self.db.save_manifest_snapshot(
            f"release_{version_id}",
            {
                "event": "publish",
                "spec": payload.spec.to_dict(),
                "synonym_pair_count": len(payload.synonym_pairs),
                "compliance_rule_count": len(payload.compliance_rules),
            },
        )
        return payload

    def resolve_active(self, channel: str, user_id: str, evaluated_at: str) -> CanaryResolution:
        """Select the unique active dictionary version for (channel, user_id, evaluated_at)."""
        bucket = compute_user_bucket(channel, user_id)
        eval_dt = parse_utc_iso(evaluated_at)

        with self.db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT * FROM lexicon_versions
                WHERE channel = ? AND status = ?
                ORDER BY effective_from DESC, bucket_start ASC
                """,
                (channel, ReleaseStatus.ACTIVE.value),
            ).fetchall()

            matched_row: sqlite3.Row | None = None
            for row in rows:
                start_dt = parse_utc_iso(str(row["effective_from"]))
                end_dt = parse_utc_iso(str(row["effective_to"]))
                if start_dt <= eval_dt < end_dt and int(row["bucket_start"]) <= bucket < int(row["bucket_end"]):
                    matched_row = row
                    break

            if matched_row is None:
                raise LexiconVersionNotFoundError(
                    f"No ACTIVE dictionary version covers channel='{channel}', "
                    f"bucket={bucket}, evaluated_at='{evaluated_at}'.",
                    details={"channel": channel, "bucket": bucket, "evaluated_at": evaluated_at},
                )
            payload = _load_payload(conn, matched_row)

        return CanaryResolution(
            version_id=payload.spec.version_id,
            fingerprint=payload.spec.fingerprint,
            channel=channel,
            user_bucket=bucket,
            bucket_start=payload.spec.bucket_start,
            bucket_end=payload.spec.bucket_end,
            evaluated_at=evaluated_at,
            payload=payload,
        )

    def rollback(
        self,
        *,
        channel: str,
        target_version_id: str,
        reason: str,
        operator: str = "system",
        extend_effective_to: str | None = None,
    ) -> RollbackReceipt:
        """Roll back active releases on a channel to target_version_id with full bucket coverage."""
        now = now_utc_iso()
        event_id = f"rb-{uuid.uuid4().hex[:12]}"

        with self.db.transaction() as conn:
            target_row = conn.execute(
                "SELECT * FROM lexicon_versions WHERE version_id = ? AND channel = ?",
                (target_version_id, channel),
            ).fetchone()
            if target_row is None:
                raise LexiconVersionNotFoundError(
                    f"Cannot roll back: target version '{target_version_id}' not found on channel '{channel}'."
                )

            other_active = conn.execute(
                """
                SELECT version_id FROM lexicon_versions
                WHERE channel = ? AND status = ? AND version_id != ?
                ORDER BY effective_from DESC
                """,
                (channel, ReleaseStatus.ACTIVE.value, target_version_id),
            ).fetchall()
            rolled_ids = tuple(str(r["version_id"]) for r in other_active)

            for rid in rolled_ids:
                conn.execute(
                    "UPDATE lexicon_versions SET status = ?, updated_at = ? WHERE version_id = ?",
                    (ReleaseStatus.ROLLED_BACK.value, now, rid),
                )

            new_eff_to = extend_effective_to or str(target_row["effective_to"])
            target_payload = _load_payload(conn, target_row)
            restored_fp = compute_version_fingerprint(
                target_version_id,
                channel,
                str(target_row["effective_from"]),
                new_eff_to,
                0,
                100,
                target_payload.synonym_pairs,
                target_payload.compliance_rules,
                salt=event_id,
            )

            conn.execute(
                """
                UPDATE lexicon_versions
                SET status = ?, effective_to = ?, bucket_start = 0, bucket_end = 100,
                    fingerprint = ?, updated_at = ?
                WHERE version_id = ?
                """,
                (ReleaseStatus.ACTIVE.value, new_eff_to, restored_fp, now, target_version_id),
            )
            conn.execute(
                """
                INSERT INTO lexicon_rollback_events (
                    event_id, channel, from_version_id, to_version_id, reason, operator, rolled_back_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    channel,
                    ",".join(rolled_ids) if rolled_ids else target_version_id,
                    target_version_id,
                    reason,
                    operator,
                    now,
                ),
            )

        manifest_file = self.db.save_manifest_snapshot(
            f"rollback_{event_id}",
            {
                "event_id": event_id,
                "channel": channel,
                "rolled_back_versions": list(rolled_ids),
                "restored_version_id": target_version_id,
                "restored_fingerprint": restored_fp,
                "reason": reason,
                "operator": operator,
                "rolled_back_at": now,
            },
        )
        return RollbackReceipt(
            event_id=event_id,
            channel=channel,
            rolled_back_versions=rolled_ids,
            restored_version_id=target_version_id,
            restored_fingerprint=restored_fp,
            reason=reason,
            operator=operator,
            rolled_back_at=now,
            manifest_path=str(manifest_file),
        )

    def get_payload(self, version_id: str) -> LexiconVersionPayload:
        with self.db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM lexicon_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if row is None:
                raise LexiconVersionNotFoundError(f"Dictionary version '{version_id}' not found.")
            return _load_payload(conn, row)

    def list_versions(self, channel: str | None = None) -> list[LexiconVersionSpec]:
        with self.db.read_only() as conn:
            if channel:
                rows = conn.execute(
                    "SELECT * FROM lexicon_versions WHERE channel = ? ORDER BY effective_from ASC, bucket_start ASC",
                    (channel,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM lexicon_versions ORDER BY channel ASC, effective_from ASC, bucket_start ASC"
                ).fetchall()
            return [_row_to_spec(r) for r in rows]

    def list_rollbacks(self, channel: str | None = None) -> list[dict[str, Any]]:
        with self.db.read_only() as conn:
            if channel:
                rows = conn.execute(
                    "SELECT * FROM lexicon_rollback_events WHERE channel = ? ORDER BY rolled_back_at DESC",
                    (channel,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM lexicon_rollback_events ORDER BY rolled_back_at DESC"
                ).fetchall()
            return [dict(r) for r in rows]
