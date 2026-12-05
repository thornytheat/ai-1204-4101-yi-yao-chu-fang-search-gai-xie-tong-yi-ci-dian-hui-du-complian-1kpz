"""SQLite WAL tamper-evident rewrite ledger with SHA-256 hash chaining and lineage queries."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from rx_synonym_router.core import LexiconDatabase, compute_payload_digest, now_utc_iso

from .contracts import (
    AuditEventType,
    ModuleLineageStage,
    RewriteReceipt,
    VersionLineageSummary,
)

GENESIS_CHAIN_HASH = "0" * 64


def _compute_chain_hash(prev_hash: str, record_body: dict[str, Any]) -> str:
    return compute_payload_digest({"prev": prev_hash, "body": record_body})


def _row_to_receipt(row: sqlite3.Row) -> RewriteReceipt:
    lineage_raw = json.loads(str(row["lineage_json"]))
    lineage = tuple(
        ModuleLineageStage(
            module_name=str(item["module_name"]),
            status=str(item["status"]),
            summary=dict(item.get("summary", {})),
        )
        for item in lineage_raw
    )
    return RewriteReceipt(
        receipt_id=str(row["receipt_id"]),
        request_id=str(row["request_id"]),
        user_id=str(row["user_id"]),
        channel=str(row["channel"]),
        event_type=AuditEventType(str(row["event_type"])),
        raw_query=str(row["raw_query"]),
        normalized_query=str(row["normalized_query"]),
        lexicon_version_id=str(row["lexicon_version_id"]),
        lexicon_fingerprint=str(row["lexicon_fingerprint"]),
        compliance_action=str(row["compliance_action"]),
        block_notice_code=str(row["block_notice_code"]),
        confidence_score=float(row["confidence_score"]),
        expanded_terms=tuple(json.loads(str(row["expanded_terms_json"]))),
        dosage_keys=tuple(json.loads(str(row["dosage_json"]))),
        query_dsl=str(row["query_dsl"]),
        lineage=lineage,
        prev_chain_hash=str(row["prev_chain_hash"]),
        chain_hash=str(row["chain_hash"]),
        created_at=str(row["created_at"]),
    )


class LineageLedgerStore:
    """Append-only SQLite WAL audit store maintaining cryptographic receipt lineage."""

    def __init__(self, db: LexiconDatabase) -> None:
        self.db = db

    def append_receipt(
        self,
        *,
        request_id: str,
        user_id: str,
        channel: str,
        event_type: AuditEventType,
        raw_query: str,
        normalized_query: str,
        lexicon_version_id: str,
        lexicon_fingerprint: str,
        compliance_action: str,
        block_notice_code: str,
        confidence_score: float,
        expanded_terms: tuple[str, ...],
        dosage_keys: tuple[str, ...],
        query_dsl: str,
        lineage: tuple[ModuleLineageStage, ...],
    ) -> RewriteReceipt:
        """Persist a new rewrite receipt chained onto the previous receipt's SHA-256 digest."""
        receipt_id = f"rcpt-{uuid.uuid4().hex[:14]}"
        created_at = now_utc_iso()
        expanded_json = json.dumps(list(expanded_terms), ensure_ascii=False)
        dosage_json = json.dumps(list(dosage_keys), ensure_ascii=False)
        lineage_json = json.dumps([stage.to_dict() for stage in lineage], ensure_ascii=False)

        with self.db.transaction() as conn:
            prev_row = conn.execute(
                "SELECT chain_hash FROM rewrite_audit_receipts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(prev_row["chain_hash"]) if prev_row else GENESIS_CHAIN_HASH

            body = {
                "receipt_id": receipt_id,
                "request_id": request_id,
                "user_id": user_id,
                "channel": channel,
                "event_type": event_type.value,
                "normalized_query": normalized_query,
                "lexicon_version_id": lexicon_version_id,
                "lexicon_fingerprint": lexicon_fingerprint,
                "compliance_action": compliance_action,
                "block_notice_code": block_notice_code,
                "query_dsl": query_dsl,
                "created_at": created_at,
            }
            chain_hash = _compute_chain_hash(prev_hash, body)

            conn.execute(
                """
                INSERT INTO rewrite_audit_receipts (
                    receipt_id, request_id, user_id, channel, event_type,
                    raw_query, normalized_query, lexicon_version_id, lexicon_fingerprint,
                    compliance_action, block_notice_code, confidence_score,
                    expanded_terms_json, dosage_json, query_dsl, lineage_json,
                    prev_chain_hash, chain_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    request_id,
                    user_id,
                    channel,
                    event_type.value,
                    raw_query,
                    normalized_query,
                    lexicon_version_id,
                    lexicon_fingerprint,
                    compliance_action,
                    block_notice_code,
                    round(confidence_score, 6),
                    expanded_json,
                    dosage_json,
                    query_dsl,
                    lineage_json,
                    prev_hash,
                    chain_hash,
                    created_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM rewrite_audit_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            return _row_to_receipt(row)

    def list_receipts(
        self,
        *,
        lexicon_version_id: str | None = None,
        compliance_action: str | None = None,
        limit: int = 50,
    ) -> list[RewriteReceipt]:
        """Query recent persisted rewrite receipts with optional version/action filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if lexicon_version_id:
            clauses.append("lexicon_version_id = ?")
            params.append(lexicon_version_id)
        if compliance_action:
            clauses.append("compliance_action = ?")
            params.append(compliance_action)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM rewrite_audit_receipts {where_sql} ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))

        with self.db.read_only() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_row_to_receipt(r) for r in rows]

    def verify_chain_integrity(self) -> tuple[bool, int]:
        """Recompute SHA-256 hash chain across all stored receipts to detect tampering."""
        with self.db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM rewrite_audit_receipts ORDER BY rowid ASC"
            ).fetchall()

        expected_prev = GENESIS_CHAIN_HASH
        for row in rows:
            if str(row["prev_chain_hash"]) != expected_prev:
                return False, len(rows)
            body = {
                "receipt_id": str(row["receipt_id"]),
                "request_id": str(row["request_id"]),
                "user_id": str(row["user_id"]),
                "channel": str(row["channel"]),
                "event_type": str(row["event_type"]),
                "normalized_query": str(row["normalized_query"]),
                "lexicon_version_id": str(row["lexicon_version_id"]),
                "lexicon_fingerprint": str(row["lexicon_fingerprint"]),
                "compliance_action": str(row["compliance_action"]),
                "block_notice_code": str(row["block_notice_code"]),
                "query_dsl": str(row["query_dsl"]),
                "created_at": str(row["created_at"]),
            }
            recomputed = _compute_chain_hash(expected_prev, body)
            if recomputed != str(row["chain_hash"]):
                return False, len(rows)
            expected_prev = recomputed
        return True, len(rows)

    def summarize_by_version(self, lexicon_version_id: str) -> VersionLineageSummary:
        """Aggregate receipt volume, action counts, and fingerprints for a dictionary version."""
        with self.db.read_only() as conn:
            rows = conn.execute(
                """
                SELECT compliance_action, lexicon_fingerprint
                FROM rewrite_audit_receipts
                WHERE lexicon_version_id = ?
                """,
                (lexicon_version_id,),
            ).fetchall()

        by_action: dict[str, int] = {}
        fingerprints: set[str] = set()
        for row in rows:
            act = str(row["compliance_action"])
            by_action[act] = by_action.get(act, 0) + 1
            fingerprints.add(str(row["lexicon_fingerprint"]))

        chain_ok, _ = self.verify_chain_integrity()
        return VersionLineageSummary(
            lexicon_version_id=lexicon_version_id,
            total_receipts=len(rows),
            by_action=by_action,
            distinct_fingerprints=tuple(sorted(fingerprints)),
            chain_verified=chain_ok,
        )
