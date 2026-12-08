"""SHA-256 hash-chained audit log stored in SQLite.

event_hash = sha256(canonical_json([prev_hash, seq, ts, event_type, actor_id, deal_id, payload]))
The first event's prev_hash is GENESIS (64 zeros).

Limits (also documented in docs/architecture.md, section "Audit limitations"):
  * The chain only detects modification of rows *without* recomputing the chain. Anyone with write
    access to the database can rewrite events and hashes consistently.
  * Checkpoints are written to the local filesystem next to the DB. Without external storage
    (WORM bucket, signed/anchored checkpoint, third-party timestamp) a checkpoint proves nothing
    about an attacker who also controls the checkpoint files.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

GENESIS = "0" * 64

CHECKPOINT_LIMITATIONS = [
    "No external or write-once storage: checkpoint and database live on the same machine.",
    "Not signed and not timestamped by a third party; a rewrite of DB + checkpoint is undetectable here.",
    "verify() detects row edits/deletions that were not re-hashed; it cannot prove the absence of a consistent rewrite.",
]


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def event_hash(prev_hash: str, seq: int, ts: str, event_type: str, actor_id: str,
               deal_id: Optional[str], payload_json: str) -> str:
    return sha256_hex(canonical([prev_hash, seq, ts, event_type, actor_id, deal_id, payload_json]))


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    count: int
    last_hash: str
    first_bad_seq: Optional[int] = None
    reason: str = ""


class AuditLog:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def append(self, event_type: str, actor_id: str, deal_id: Optional[str], payload: dict) -> int:
        """Append one event. Must be called inside state_store.transaction()."""
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload_json = canonical(payload)
        last = self.conn.execute(
            "SELECT seq, event_hash FROM audit_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = last["event_hash"] if last else GENESIS
        # seq is assigned by SQLite; compute the hash after reserving the next seq.
        next_seq = (last["seq"] + 1) if last else 1
        digest = event_hash(prev_hash, next_seq, ts, event_type, actor_id, deal_id, payload_json)
        cur = self.conn.execute(
            "INSERT INTO audit_events (seq, ts, event_type, actor_id, deal_id, payload_json, prev_hash, event_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (next_seq, ts, event_type, actor_id, deal_id, payload_json, prev_hash, digest),
        )
        return int(cur.lastrowid)

    def _rows(self):
        return self.conn.execute("SELECT * FROM audit_events ORDER BY seq ASC").fetchall()

    def verify(self) -> VerifyResult:
        prev = GENESIS
        count = 0
        expected_seq = 1
        for row in self._rows():
            if row["seq"] != expected_seq:
                return VerifyResult(False, count, prev, expected_seq, "sequence gap or deleted event")
            if row["prev_hash"] != prev:
                return VerifyResult(False, count, prev, row["seq"], "prev_hash does not link to previous event")
            recomputed = event_hash(row["prev_hash"], row["seq"], row["ts"], row["event_type"],
                                    row["actor_id"], row["deal_id"], row["payload_json"])
            if recomputed != row["event_hash"]:
                return VerifyResult(False, count, prev, row["seq"], "event_hash mismatch (row modified)")
            prev = row["event_hash"]
            count += 1
            expected_seq += 1
        return VerifyResult(True, count, prev)

    def export_jsonl(self, path: Path) -> int:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = self._rows()
        with path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(canonical({
                    "seq": row["seq"],
                    "ts": row["ts"],
                    "event_type": row["event_type"],
                    "actor_id": row["actor_id"],
                    "deal_id": row["deal_id"],
                    "payload": json.loads(row["payload_json"]),
                    "prev_hash": row["prev_hash"],
                    "event_hash": row["event_hash"],
                }) + "\n")
        return len(rows)

    def checkpoint(self, path: Path) -> dict:
        """Write a checkpoint (last seq + last hash) and return it. See CHECKPOINT_LIMITATIONS."""
        result = self.verify()
        if not result.ok:
            raise RuntimeError(f"refusing checkpoint: chain invalid at seq {result.first_bad_seq}: {result.reason}")
        data = {
            "schema": "audit-checkpoint/1",
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event_count": result.count,
            "last_hash": result.last_hash,
            "limitations": CHECKPOINT_LIMITATIONS,
        }
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return data
