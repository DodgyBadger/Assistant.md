"""Transactional age-based expiry of shared chat originals, without image hydration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic_ai.messages import NativeToolReturnPart, ToolReturnPart

from core.chat.image_storage import expire_image_references, metadata_message
from core.utils.messages import extract_role_and_text, render_content_text


class StaleImageTrimPreview(ValueError):
    """The selected originals or their durable owners changed after preview."""


@dataclass(frozen=True)
class _Record:
    kind: str
    session: str
    key: str
    created_at: str
    values: tuple[str, ...]


# Table/key/JSON columns are implementation-owned, never request parameters.
_RECORDS = {
    "message": ("chat_messages", "sequence_index", ("message_json",)),
    "checkpoint": (
        "chat_compaction_checkpoints",
        "checkpoint_id",
        ("summary_message_json", "replacement_history_json"),
    ),
    "review": ("chat_deferred_reviews", "artifact_ref", ("resume_messages_json",)),
}


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def trim_images(
    conn: sqlite3.Connection,
    *,
    vault_name: str,
    authorized_sessions: set[str],
    active_sessions: set[str],
    older_than_days: int | None,
    dry_run: bool,
    preview_token: str | None,
) -> dict[str, Any]:
    """Preview or expire entire originals only when every owner can be updated."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE" if not dry_run else "BEGIN")
    now = datetime.now(UTC)
    cutoff = (
        now - timedelta(days=older_than_days) if older_than_days is not None else None
    )
    records: dict[tuple[str, str, str], _Record] = {}
    for kind, (table, key, columns) in _RECORDS.items():
        rows = conn.execute(
            f"SELECT DISTINCT t.session_id, t.{key}, t.created_at, {', '.join('t.'+column for column in columns)} "
            f"FROM {table} AS t JOIN chat_image_owners AS o "
            f"ON o.vault_name=t.vault_name AND o.session_id=t.session_id AND o.owner_kind=? AND o.owner_key=CAST(t.{key} AS TEXT) "
            "WHERE t.vault_name=?",
            (kind, vault_name),
        )
        for row in rows:
            record = _Record(
                kind,
                str(row[0]),
                str(row[1]),
                str(row[2]),
                tuple(str(value or "null") for value in tuple(row)[3:]),
            )
            records[(kind, record.session, record.key)] = record
    protected_sessions = set(active_sessions)
    protected_sessions.update(
        str(row[0])
        for row in conn.execute(
            "SELECT session_id FROM chat_deferred_reviews WHERE vault_name=? AND status IN ('pending','resuming')",
            (vault_name,),
        )
    )
    # Retired pending map evidence hashes raw intervals; preserve its source until repaired.
    for row in conn.execute(
        "SELECT session_id, metadata_json FROM chat_compaction_checkpoints WHERE vault_name=?",
        (vault_name,),
    ):
        if json.loads(row[1] or "{}").get("pending_evidence"):
            protected_sessions.add(str(row[0]))
    groups: dict[str, list[tuple[_Record, int]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT o.owner_kind,o.session_id,o.owner_key,o.digest,b.byte_length "
        "FROM chat_image_owners o JOIN chat_image_blobs b USING(vault_name,digest) WHERE o.vault_name=?",
        (vault_name,),
    ):
        owned_record = records.get((str(row[0]), str(row[1]), str(row[2])))
        if owned_record is None:
            raise ValueError("An image owner does not identify a durable record")
        groups[str(row[3])].append((owned_record, int(row[4])))
    eligible: set[str] = set()
    protected = 0
    inventory = []
    for digest, owners in sorted(groups.items()):
        if not any(record.session in authorized_sessions for record, _ in owners):
            continue
        canonical_dates = [
            _timestamp(record.created_at)
            for record, _ in owners
            if record.kind == "message"
        ]
        age = (
            max(canonical_dates)
            if canonical_dates
            else min(_timestamp(record.created_at) for record, _ in owners)
        )
        unavailable = any(
            record.session not in authorized_sessions
            or record.session in protected_sessions
            for record, _ in owners
        )
        if unavailable or (cutoff is not None and age >= cutoff):
            protected += 1
        else:
            eligible.add(digest)
        owners.sort(key=lambda owner: (owner[0].kind, owner[0].session, owner[0].key))
        inventory.append(
            (
                digest,
                [
                    (
                        record.kind,
                        record.session,
                        record.key,
                        record.created_at,
                        record.values,
                        size,
                    )
                    for record, size in owners
                ],
                unavailable,
            )
        )
    affected = {
        record.session for digest in eligible for record, _size in groups[digest]
    }
    revisions = sorted(
        (str(row[0]), int(json.loads(row[1] or "{}").get("history_revision") or 0))
        for row in conn.execute(
            "SELECT session_id,metadata_json FROM chat_sessions WHERE vault_name=?",
            (vault_name,),
        )
        if str(row[0]) in affected
    )
    token = hashlib.sha256(
        json.dumps(
            (vault_name, older_than_days, inventory, sorted(eligible), revisions),
            sort_keys=True,
        ).encode()
    ).hexdigest()
    selected_owners: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for digest in eligible:
        for record, _size in groups[digest]:
            selected_owners[(record.kind, record.session, record.key)].add(digest)
    changes: list[tuple[_Record, tuple[str, ...]]] = []
    occurrences = 0
    for record in records.values():
        owned_digests = selected_owners.get(
            (record.kind, record.session, record.key), set()
        )
        if not owned_digests:
            continue
        values = []
        removed = 0
        seen: set[str] = set()
        for encoded in record.values:
            updated, count, removed_digests = expire_image_references(
                encoded, owned_digests, removed_at=now.isoformat()
            )
            seen.update(removed_digests)
            values.append(updated)
            removed += count
        if seen != owned_digests:
            raise ValueError(
                "An image owner has no matching stored image reference; cleanup was not applied"
            )
        if removed:
            occurrences += removed
            changes.append((record, tuple(values)))
    reclaimable = sum(groups[digest][0][1] for digest in eligible)
    result = {
        "preview_token": token,
        "eligible_originals": len(eligible),
        "reclaimable_bytes": reclaimable,
        "protected_originals": protected,
        "affected_sessions": len({record.session for record, _ in changes}),
        "image_occurrences": occurrences,
        "removed_originals": 0,
        "removed_bytes": 0,
    }
    if dry_run:
        conn.rollback()
        return result
    if not preview_token or preview_token != token:
        raise StaleImageTrimPreview(
            "Image ownership changed; preview the cleanup again."
        )
    for record, updated_values in changes:
        table, key, columns = _RECORDS[record.kind]
        assignments = ", ".join(column + "=?" for column in columns)
        parameters: list[Any] = list(updated_values)
        if record.kind == "message":
            message = metadata_message(updated_values[0])
            for part in message.parts:
                if isinstance(part, ToolReturnPart | NativeToolReturnPart):
                    text = render_content_text(part.content)
                    if "[IMAGE REMOVED]" not in text:
                        continue
                    for event in conn.execute(
                        "SELECT id,result_metadata_json FROM chat_tool_events WHERE vault_name=? AND session_id=? AND tool_call_id=? AND event_type IN ('result','overflow_cached')",
                        (vault_name, record.session, part.tool_call_id),
                    ).fetchall():
                        metadata = json.loads(event[1] or "{}")
                        metadata["image_availability"] = "removed"
                        conn.execute(
                            "UPDATE chat_tool_events SET result_text=?,result_metadata_json=? WHERE id=?",
                            (text, json.dumps(metadata), event[0]),
                        )
            assignments += ", content_text=?"
            parameters.append(
                extract_role_and_text(metadata_message(updated_values[0]))[1]
            )
        conn.execute(
            f"UPDATE {table} SET {assignments} WHERE vault_name=? AND session_id=? AND {key}=?",
            (*parameters, vault_name, record.session, record.key),
        )
    for digest in eligible:
        conn.execute(
            "DELETE FROM chat_image_owners WHERE vault_name=? AND digest=?",
            (vault_name, digest),
        )
        if conn.execute(
            "SELECT 1 FROM chat_image_blobs WHERE vault_name=? AND digest=?",
            (vault_name, digest),
        ).fetchone():
            raise RuntimeError("Expired image retained unexpected owners")
    for session in {record.session for record, _ in changes}:
        row = conn.execute(
            "SELECT metadata_json FROM chat_sessions WHERE vault_name=? AND session_id=?",
            (vault_name, session),
        ).fetchone()
        metadata = json.loads(row[0] or "{}")
        metadata["history_revision"] = int(metadata.get("history_revision") or 0) + 1
        conn.execute(
            "UPDATE chat_sessions SET metadata_json=? WHERE vault_name=? AND session_id=?",
            (json.dumps(metadata), vault_name, session),
        )
    conn.commit()
    result.update(removed_originals=len(eligible), removed_bytes=reclaimable)
    return result
