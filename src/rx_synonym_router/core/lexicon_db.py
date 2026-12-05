"""SQLite WAL persistence engine, atomic JSON manifest writer, and policy loader."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterator


class RouterError(Exception):
    """Base exception for pharmaceutical query router failures."""

    code: str = "ROUTER_ERROR"

    def __init__(self, message: str, *, code: str | None = None, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.details = details or {}


class LexiconOverlapError(RouterError):
    """Raised when a dictionary version's effective time window overlaps an existing active release."""

    code = "LEXICON_WINDOW_OVERLAP"


class LexiconVersionNotFoundError(RouterError):
    """Raised when a requested dictionary version does not exist or has no active window."""

    code = "LEXICON_VERSION_NOT_FOUND"


class PolicyLoadError(RouterError):
    """Raised when the router policy JSON configuration cannot be loaded."""

    code = "POLICY_LOAD_ERROR"


class QueryValidationError(RouterError):
    """Raised when an incoming patient search query violates structural bounds."""

    code = "QUERY_VALIDATION_ERROR"


def now_utc_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 Z format."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(value: str) -> datetime.datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def compute_payload_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest for canonical JSON payloads."""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_atomic_manifest(target_path: Path, payload: dict[str, Any]) -> Path:
    """Atomically persist a JSON manifest via temp file + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".manifest_", suffix=".tmp", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target_path


def load_rx_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load runtime policy settings from configs/rx_policy.json."""
    candidates: list[Path] = []
    if policy_path is not None:
        candidates.append(Path(policy_path))
    env_path = os.environ.get("RX_ROUTER_POLICY_PATH")
    if env_path:
        candidates.append(Path(env_path))
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "configs" / "rx_policy.json")
    candidates.append(Path.cwd() / "configs" / "rx_policy.json")

    for candidate in candidates:
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise PolicyLoadError(f"Failed to parse policy file {candidate}: {exc}") from exc
            if not isinstance(data, dict):
                raise PolicyLoadError(f"Policy file {candidate} must contain a JSON object.")
            return data

    raise PolicyLoadError("No readable rx_policy.json found in configured paths.")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lexicon_versions (
    version_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT NOT NULL,
    bucket_start INTEGER NOT NULL,
    bucket_end INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    release_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lexicon_channel_status
    ON lexicon_versions(channel, status, effective_from, effective_to);

CREATE TABLE IF NOT EXISTS lexicon_synonym_pairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL,
    left_term TEXT NOT NULL,
    right_term TEXT NOT NULL,
    atc_code TEXT NOT NULL DEFAULT '',
    otc_class TEXT NOT NULL DEFAULT 'UNKNOWN',
    FOREIGN KEY (version_id) REFERENCES lexicon_versions(version_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_synonym_version
    ON lexicon_synonym_pairs(version_id);

CREATE TABLE IF NOT EXISTS lexicon_compliance_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    term TEXT NOT NULL,
    action TEXT NOT NULL,
    risk_category TEXT NOT NULL,
    priority INTEGER NOT NULL,
    notice_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    FOREIGN KEY (version_id) REFERENCES lexicon_versions(version_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_compliance_version
    ON lexicon_compliance_rules(version_id, priority DESC);

CREATE TABLE IF NOT EXISTS lexicon_rollback_events (
    event_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    from_version_id TEXT NOT NULL,
    to_version_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    operator TEXT NOT NULL,
    rolled_back_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rewrite_audit_receipts (
    receipt_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    event_type TEXT NOT NULL,
    raw_query TEXT NOT NULL,
    normalized_query TEXT NOT NULL,
    lexicon_version_id TEXT NOT NULL,
    lexicon_fingerprint TEXT NOT NULL,
    compliance_action TEXT NOT NULL,
    block_notice_code TEXT NOT NULL DEFAULT '',
    confidence_score REAL NOT NULL,
    expanded_terms_json TEXT NOT NULL,
    dosage_json TEXT NOT NULL,
    query_dsl TEXT NOT NULL,
    lineage_json TEXT NOT NULL,
    prev_chain_hash TEXT NOT NULL,
    chain_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_version
    ON rewrite_audit_receipts(lexicon_version_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_audit_action
    ON rewrite_audit_receipts(compliance_action, created_at DESC);
"""


class LexiconDatabase:
    """Thread-safe SQLite WAL database manager for dictionary versions and rewrite audit logs."""

    def __init__(self, db_path: str | Path, manifest_dir: str | Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.manifest_dir = Path(manifest_dir) if manifest_dir else self.db_path.parent / "manifests"
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _initialize(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA_SQL)
                conn.commit()
            finally:
                conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a locked SQLite connection wrapped in an explicit transaction."""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextlib.contextmanager
    def read_only(self) -> Iterator[sqlite3.Connection]:
        """Yield a locked read connection."""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    def get_journal_mode(self) -> str:
        """Inspect active SQLite journal mode (expected: wal)."""
        with self.read_only() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def save_manifest_snapshot(self, name: str, payload: dict[str, Any]) -> Path:
        """Persist an atomic JSON snapshot into the manifest directory."""
        safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in name)
        return write_atomic_manifest(self.manifest_dir / f"{safe_name}.json", payload)
