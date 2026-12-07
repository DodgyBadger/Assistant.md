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

from core.chat.chat_store import (
    ChatStore,
    StoredChatToolEvent,
    tool_call_events_are_unambiguous,
)
from core.chat.image_storage import (
    ExpiredImageReferences,
    expire_image_references,
    image_slots,
    metadata_message,
)
from core.utils.messages import extract_role_and_text, render_content_text


class StaleImageTrimPreview(ValueError):
    """The selected originals or their durable owners changed after preview."""


@dataclass(frozen=True)
class _Record:
    kind: str
    session: str
    key: str
    created_at: str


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
    principal_id: str,
    active_sessions: set[str],
    older_than_days: int | None,
    dry_run: bool,
    preview_token: str | None,
) -> dict[str, Any]:
    """Preview or expire entire originals only when every owner can be updated."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE" if not dry_run else "BEGIN")
    # Resolve ownership in the same snapshot as the selected image owners.
    authorized_sessions = {
        str(row[0])
        for row in conn.execute(
            "SELECT session_id FROM chat_sessions WHERE vault_name=? AND owner_principal_id=?",
            (vault_name, principal_id),
        )
    }
    now = datetime.now(UTC)
    cutoff = (
        now - timedelta(days=older_than_days) if older_than_days is not None else None
    )
    records: dict[tuple[str, str, str], _Record] = {}
    for kind, (table, key, _columns) in _RECORDS.items():
        rows = conn.execute(
            f"SELECT DISTINCT t.session_id, t.{key}, t.created_at "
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
    # A converted checkpoint can still point to a legacy inline canonical row.
    # Expiring only the checkpoint copy would invalidate its origin fingerprint.
    # Skip JSON expansion for checkpoints that own no blobs. Legacy replacements
    # can include large inline originals that are outside the trim inventory.
    mixed_storage_digests = {
        str(row[0])
        for row in conn.execute(
            """
            SELECT DISTINCT image.value ->> '$.digest'
            FROM chat_compaction_checkpoints AS checkpoint
            JOIN json_each(CASE WHEN EXISTS (
                SELECT 1 FROM chat_image_owners AS owned
                WHERE owned.vault_name=checkpoint.vault_name
                  AND owned.session_id=checkpoint.session_id
                  AND owned.owner_kind='checkpoint'
                  AND owned.owner_key=checkpoint.checkpoint_id
            ) THEN checkpoint.replacement_history_json END) AS replacement
            JOIN json_each(replacement.value, '$._assistantmd_images.images') AS image
            JOIN json_each(checkpoint.replacement_source_sequence_indexes_json) AS origin
            WHERE checkpoint.vault_name=?
              AND origin.key=replacement.key AND origin.type='integer'
              AND EXISTS (
                  SELECT 1 FROM chat_image_owners AS owned
                  WHERE owned.vault_name=checkpoint.vault_name
                    AND owned.session_id=checkpoint.session_id
                    AND owned.owner_kind='checkpoint'
                    AND owned.owner_key=checkpoint.checkpoint_id
                    AND owned.digest=image.value ->> '$.digest'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM chat_image_owners AS owned
                  WHERE owned.vault_name=checkpoint.vault_name
                    AND owned.session_id=checkpoint.session_id
                    AND owned.owner_kind='message'
                    AND owned.owner_key=CAST(origin.value AS TEXT)
                    AND owned.digest=image.value ->> '$.digest'
              )
            """,
            (vault_name,),
        )
    }
    eligible: set[str] = set()
    protected = 0
    fingerprint = hashlib.sha256(json.dumps((vault_name, older_than_days)).encode())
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
        unavailable = digest in mixed_storage_digests or any(
            record.session not in authorized_sessions
            or record.session in protected_sessions
            for record, _ in owners
        )
        if unavailable or (cutoff is not None and age >= cutoff):
            protected += 1
        else:
            eligible.add(digest)
        owners.sort(key=lambda owner: (owner[0].kind, owner[0].session, owner[0].key))
        fingerprint.update(
            json.dumps(
                (
                    digest,
                    [
                        (
                            record.kind,
                            record.session,
                            record.key,
                            record.created_at,
                            size,
                        )
                        for record, size in owners
                    ],
                    digest in eligible,
                )
            ).encode()
        )
    selected_owners: dict[_Record, set[str]] = defaultdict(set)
    for digest in eligible:
        for record, _size in groups[digest]:
            selected_owners[record].add(digest)
    selected_records = sorted(
        selected_owners, key=lambda record: (record.kind, record.session, record.key)
    )
    affected = {record.session for record in selected_records}
    revisions = sorted(
        (str(row[0]), int(json.loads(row[1] or "{}").get("history_revision") or 0))
        for row in conn.execute(
            "SELECT session_id,metadata_json FROM chat_sessions WHERE vault_name=?",
            (vault_name,),
        )
        if str(row[0]) in affected
    )
    fingerprint.update(json.dumps(revisions).encode())
    occurrences = 0
    removed_at = now.isoformat()
    # Read each selected record once for preview. Keep only a record's values in
    # memory, even when a checkpoint or review owns many distinct originals.
    for record in selected_records:
        values = _read_record(conn, vault_name, record)
        for value in values:
            fingerprint.update(json.dumps(len(value)).encode() + b":")
            for offset in range(0, len(value), 65536):
                fingerprint.update(value[offset : offset + 65536].encode())
        if dry_run:
            occurrences += sum(
                value.occurrences
                for value in _expire_record(values, selected_owners[record], removed_at)
            )
    token = fingerprint.hexdigest()
    reclaimable = sum(groups[digest][0][1] for digest in eligible)
    result = {
        "preview_token": token,
        "eligible_originals": len(eligible),
        "reclaimable_bytes": reclaimable,
        "protected_originals": protected,
        "affected_sessions": len(affected),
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
    # The same immediate transaction protects the second pass. Update each
    # record as it is rewritten instead of buffering the new transcript corpus.
    declaration_counts: dict[str, dict[str, int]] = {}
    for record in selected_records:
        expired = _expire_record(
            _read_record(conn, vault_name, record), selected_owners[record], removed_at
        )
        _write_record(conn, vault_name, record, expired, declaration_counts)
        occurrences += sum(value.occurrences for value in expired)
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
    for session in affected:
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
    result.update(
        image_occurrences=occurrences,
        removed_originals=len(eligible),
        removed_bytes=reclaimable,
    )
    return result


def _read_record(
    conn: sqlite3.Connection, vault_name: str, record: _Record
) -> tuple[str, ...]:
    table, key, columns = _RECORDS[record.kind]
    row = conn.execute(
        f"SELECT {', '.join(columns)} FROM {table} WHERE vault_name=? AND session_id=? AND {key}=?",
        (vault_name, record.session, record.key),
    ).fetchone()
    if row is None:
        raise ValueError("An image owner does not identify a durable record")
    return tuple(str(value or "null") for value in row)


def _expire_record(
    values: tuple[str, ...], owned_digests: set[str], removed_at: str
) -> tuple[ExpiredImageReferences, ...]:
    expired = tuple(
        expire_image_references(value, owned_digests, removed_at=removed_at)
        for value in values
    )
    if set().union(*(value.digests for value in expired)) != owned_digests:
        raise ValueError(
            "An image owner has no matching stored image reference; cleanup was not applied"
        )
    return expired


def _write_record(
    conn: sqlite3.Connection,
    vault_name: str,
    record: _Record,
    expired: tuple[ExpiredImageReferences, ...],
    declaration_counts: dict[str, dict[str, int]],
) -> None:
    table, key, columns = _RECORDS[record.kind]
    assignments = ", ".join(column + "=?" for column in columns)
    parameters = [value.encoded for value in expired]
    if record.kind == "message":
        message = metadata_message(expired[0].encoded)
        retained_image_parts = {
            part_index for part_index, _item, _image in image_slots(message)
        }
        for _message_index, part_index in sorted(expired[0].changed_parts):
            part = message.parts[part_index]
            if not isinstance(part, ToolReturnPart | NativeToolReturnPart):
                continue
            events = conn.execute(
                "SELECT id,tool_name,event_type,created_at,result_metadata_json FROM chat_tool_events "
                "WHERE vault_name=? AND session_id=? AND tool_call_id=? ORDER BY id LIMIT 3",
                (vault_name, record.session, part.tool_call_id),
            ).fetchall()
            if (
                len(events) != 2
                or events[1]["tool_name"] != part.tool_name
                or not tool_call_events_are_unambiguous(
                    [
                        StoredChatToolEvent(
                            tool_call_id=part.tool_call_id,
                            tool_name=event["tool_name"],
                            event_type=event["event_type"],
                            created_at=event["created_at"],
                        )
                        for event in events
                    ]
                )
            ):
                continue
            # A fork can retain a declaration without copying ambiguous events.
            # A later invocation can then be the only persisted call/result pair.
            if record.session not in declaration_counts:
                declaration_counts[record.session] = (
                    ChatStore._tool_call_declaration_counts_from_conn(
                        conn, record.session, vault_name
                    )
                )
            if declaration_counts[record.session].get(part.tool_call_id) != 1:
                continue
            result = events[1]
            metadata = json.loads(result["result_metadata_json"] or "{}")
            metadata["image_availability"] = (
                "partially_removed" if part_index in retained_image_parts else "removed"
            )
            conn.execute(
                "UPDATE chat_tool_events SET result_text=?,result_metadata_json=? WHERE id=?",
                (render_content_text(part.content), json.dumps(metadata), result["id"]),
            )
        assignments += ", content_text=?"
        parameters.append(extract_role_and_text(message)[1])
    conn.execute(
        f"UPDATE {table} SET {assignments} WHERE vault_name=? AND session_id=? AND {key}=?",
        (*parameters, vault_name, record.session, record.key),
    )
