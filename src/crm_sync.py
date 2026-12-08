"""Idempotent CRM sandbox sync with retry and read-back verification.

The "CRM" is a SQLite table in the same database, so state, audit and CRM writes share one
transaction boundary. Real CRM integration would replace SandboxCRM; the idempotency and
read-back rules stay the same.

Idempotency:
  * idempotency_key = sha256(["crm-opportunity", deal_id, version_hash]).
    Replaying the same approved version returns the existing record (no second row).
  * external_id is unique per deal. A new approved version updates that one opportunity.

Simulated fault:
  * SandboxCRM.arm_timeouts(n): the next n writes COMMIT on the CRM side, then raise
    TransientCRMError as if the HTTP response was lost. A naive retry would duplicate.
    The retry carries the same idempotency key, so it is a replay, not a duplicate.

Read-back:
  * After the write(s) the record is read back by external_id. It must exist exactly once,
    carry the same idempotency key, and have a payload_hash equal to the expected payload.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List

from src.audit_log import AuditLog, canonical, sha256_hex

SYNC_SYSTEM_ACTOR = "system"


class TransientCRMError(RuntimeError):
    """Retryable failure (e.g. timeout / lost response)."""


class CRMVerificationError(RuntimeError):
    """Read-back did not match the expected state."""


@dataclass(frozen=True)
class SyncResult:
    deal_id: str
    external_id: str
    version_hash: str
    idempotency_key: str
    payload_hash: str
    attempts: int
    write_outcome: str  # inserted | updated | replayed
    record_count: int
    read_back_ok: bool

    @property
    def retried(self) -> bool:
        return self.attempts > 1


def external_id_for(deal_id: str) -> str:
    return f"OPP-{deal_id}"


def idempotency_key(deal_id: str, version_hash: str) -> str:
    return sha256_hex(canonical(["crm-opportunity", deal_id, version_hash]))


def payload_hash(payload: dict) -> str:
    return sha256_hex(canonical(payload))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SandboxCRM:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._timeouts_left = 0

    def arm_timeouts(self, count: int) -> None:
        self._timeouts_left = max(0, int(count))

    def write(self, key: str, external_id: str, deal_id: str, payload_json: str, digest: str) -> str:
        existing_by_key = self.conn.execute(
            "SELECT external_id FROM crm_sandbox_opportunities WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if existing_by_key is not None:
            outcome = "replayed"
        else:
            existing = self.conn.execute(
                "SELECT external_id FROM crm_sandbox_opportunities WHERE external_id = ?", (external_id,)
            ).fetchone()
            if existing is not None:
                self.conn.execute(
                    "UPDATE crm_sandbox_opportunities SET idempotency_key=?, payload_json=?, payload_hash=?, updated_at=? "
                    "WHERE external_id=?",
                    (key, payload_json, digest, _now(), external_id),
                )
                outcome = "updated"
            else:
                self.conn.execute(
                    "INSERT INTO crm_sandbox_opportunities (external_id, deal_id, idempotency_key, payload_json, payload_hash, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (external_id, deal_id, key, payload_json, digest, _now()),
                )
                outcome = "inserted"

        if self._timeouts_left > 0:
            self._timeouts_left -= 1
            raise TransientCRMError("simulated timeout: CRM committed the write, response was lost")
        return outcome

    def read_back(self, external_id: str) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM crm_sandbox_opportunities WHERE external_id = ?", (external_id,)
        ).fetchall()


def sync_opportunity(conn: sqlite3.Connection, audit: AuditLog, crm: SandboxCRM,
                     deal_id: str, version_hash: str, payload: dict, max_attempts: int = 3) -> SyncResult:
    """Run inside state_store.transaction(). Returns a result; the caller decides on failure."""
    ext = external_id_for(deal_id)
    key = idempotency_key(deal_id, version_hash)
    payload_json = canonical(payload)
    digest = payload_hash(payload)

    attempts = 0
    outcome = None
    while attempts < max_attempts:
        attempts += 1
        try:
            outcome = crm.write(key, ext, deal_id, payload_json, digest)
            break
        except TransientCRMError as exc:
            audit.append("CRM_SYNC_RETRY", SYNC_SYSTEM_ACTOR, deal_id, {
                "attempt": attempts,
                "error": str(exc),
                "idempotency_key": key,
                "external_id": ext,
            })
    if outcome is None:
        audit.append("CRM_SYNC_FAILED", SYNC_SYSTEM_ACTOR, deal_id, {"attempts": attempts, "external_id": ext})
        return SyncResult(deal_id, ext, version_hash, key, digest, attempts, "none", 0, False)

    rows = crm.read_back(ext)
    # Compare the stored payload itself: recompute the digest from payload_json and require the
    # stored hash, the stored JSON and the expected JSON to agree. A stored hash alone can be forged.
    read_back_ok = (
        len(rows) == 1
        and rows[0]["idempotency_key"] == key
        and rows[0]["payload_json"] == payload_json
        and sha256_hex(rows[0]["payload_json"]) == digest
        and rows[0]["payload_hash"] == digest
    )
    audit.append("CRM_SYNC_VERIFIED" if read_back_ok else "CRM_SYNC_VERIFICATION_FAILED", SYNC_SYSTEM_ACTOR, deal_id, {
        "external_id": ext,
        "write_outcome": outcome,
        "attempts": attempts,
        "record_count": len(rows),
        "expected_payload_hash": digest,
        "read_back_payload_hash": rows[0]["payload_hash"] if rows else None,
        "version_hash": version_hash,
    })
    return SyncResult(deal_id, ext, version_hash, key, digest, attempts, outcome, len(rows), read_back_ok)
