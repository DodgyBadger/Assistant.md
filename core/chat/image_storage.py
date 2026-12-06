"""Versioned image persistence with session-owned immutable SQLite originals."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError
from pydantic_ai.messages import (
    BinaryContent,
    FilePart,
    ModelMessage,
    NativeToolReturnPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_core import to_json

from core.utils.image_validation import read_image_dimensions

_ADAPTER: TypeAdapter[ModelMessage] = TypeAdapter(ModelMessage)
_LIST_ADAPTER: TypeAdapter[list[ModelMessage]] = TypeAdapter(list[ModelMessage])
_MANIFEST = "_assistantmd_images"
OwnerKind = Literal["message", "checkpoint", "review"]


class ImageStorageError(ValueError):
    """Stored image references cannot be safely resolved for their owner."""


@dataclass(frozen=True)
class ImageOwner:
    vault_name: str
    session_id: str
    kind: OwnerKind
    key: str

    @property
    def parameters(self) -> tuple[str, str, str, str]:
        return self.vault_name, self.session_id, self.kind, self.key


def ensure_image_schema(conn: sqlite3.Connection) -> None:
    """Add storage only; never convert inline history during schema admission."""
    conn.execute("""CREATE TABLE IF NOT EXISTS chat_image_blobs (
        vault_name TEXT NOT NULL, digest TEXT NOT NULL, data BLOB NOT NULL,
        byte_length INTEGER NOT NULL, width INTEGER, height INTEGER,
        PRIMARY KEY (vault_name, digest)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS chat_image_owners (
        vault_name TEXT NOT NULL, session_id TEXT NOT NULL,
        owner_kind TEXT NOT NULL CHECK(owner_kind IN ('message','checkpoint','review')),
        owner_key TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY (vault_name, session_id, owner_kind, owner_key, digest),
        FOREIGN KEY (session_id, vault_name) REFERENCES chat_sessions(session_id,vault_name) ON DELETE CASCADE,
        FOREIGN KEY (vault_name,digest) REFERENCES chat_image_blobs(vault_name,digest)
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_image_owners_blob ON chat_image_owners(vault_name,digest)"
    )
    conn.execute("""CREATE TRIGGER IF NOT EXISTS chat_image_immutable
        BEFORE UPDATE ON chat_image_blobs BEGIN
        SELECT RAISE(ABORT, 'Chat image originals are immutable'); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS chat_image_reclaim
        AFTER DELETE ON chat_image_owners BEGIN
        DELETE FROM chat_image_blobs WHERE vault_name=OLD.vault_name AND digest=OLD.digest
        AND NOT EXISTS (SELECT 1 FROM chat_image_owners
            WHERE vault_name=OLD.vault_name AND digest=OLD.digest); END""")
    for table, kind, key in (
        ("chat_messages", "message", "sequence_index"),
        ("chat_compaction_checkpoints", "checkpoint", "checkpoint_id"),
        ("chat_deferred_reviews", "review", "artifact_ref"),
    ):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {table}_image_release
            AFTER DELETE ON {table} BEGIN
            DELETE FROM chat_image_owners WHERE vault_name=OLD.vault_name
                AND session_id=OLD.session_id AND owner_kind='{kind}'
                AND owner_key=CAST(OLD.{key} AS TEXT); END""")


def _image_slots(message: ModelMessage) -> list[tuple[int, int | None, BinaryContent]]:
    slots: list[tuple[int, int | None, BinaryContent]] = []
    for index, part in enumerate(message.parts):
        if not isinstance(
            part, UserPromptPart | ToolReturnPart | NativeToolReturnPart | FilePart
        ):
            continue
        content = part.content
        if isinstance(content, BinaryContent) and content.is_image:
            slots.append((index, None, content))
        elif isinstance(content, Sequence) and not isinstance(content, str | bytes):
            slots.extend(
                (index, item, value)
                for item, value in enumerate(content)
                if isinstance(value, BinaryContent) and value.is_image
            )
    return slots


def encode_message(
    conn: sqlite3.Connection, owner: ImageOwner, message: ModelMessage
) -> str:
    """Store bytes and links in the caller's transaction, without base64 expansion."""
    slots = _image_slots(message)
    if not slots:
        return _ADAPTER.dump_json(message).decode()
    if not conn.in_transaction:
        raise ImageStorageError("Image persistence requires an owning transaction")
    exclusions: dict[str, Any] = {"parts": {}}
    manifest = []
    for part_index, item_index, image in slots:
        digest = hashlib.sha256(image.data).hexdigest()
        dimensions = read_image_dimensions(image.data)
        conn.execute(
            """INSERT OR IGNORE INTO chat_image_blobs
            (vault_name,digest,data,byte_length,width,height) VALUES (?,?,?,?,?,?)""",
            (
                owner.vault_name,
                digest,
                image.data,
                len(image.data),
                dimensions[0] if dimensions else None,
                dimensions[1] if dimensions else None,
            ),
        )
        conn.execute(
            """INSERT OR IGNORE INTO chat_image_owners
            (vault_name,session_id,owner_kind,owner_key,digest) VALUES (?,?,?,?,?)""",
            (*owner.parameters, digest),
        )
        part_exclusion = exclusions["parts"].setdefault(part_index, {"content": {}})
        if item_index is None:
            part_exclusion["content"] = {"data"}
        else:
            part_exclusion["content"][item_index] = {"data"}
        manifest.append({"part": part_index, "item": item_index, "digest": digest})
    payload = _ADAPTER.dump_python(message, mode="json", exclude=exclusions)
    for entry in manifest:
        _slot(payload, entry)["data"] = {"assistantmd_image": entry["digest"]}
    payload[_MANIFEST] = {"version": 1, "images": manifest}
    return to_json(payload).decode()


def _slot(payload: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    part_index, item_index = entry["part"], entry["item"]
    if (
        type(part_index) is not int
        or part_index < 0
        or (item_index is not None and (type(item_index) is not int or item_index < 0))
    ):
        raise ImageStorageError("Invalid image position")
    digest = entry["digest"]
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise ImageStorageError("Invalid image digest")
    part = payload["parts"][part_index]
    if not isinstance(part, dict):
        raise ImageStorageError("Invalid image part")
    if part.get("part_kind") not in {
        "user-prompt",
        "tool-return",
        "native-tool-return",
        "file",
    }:
        raise ImageStorageError("Invalid image content position")
    content = part["content"]
    value = content if entry["item"] is None else content[entry["item"]]
    if (
        not isinstance(value, dict)
        or value.get("kind") != "binary"
        or not str(value.get("media_type", "")).startswith("image/")
    ):
        raise ImageStorageError("Invalid image content reference")
    return value


def _resolve(payload: dict[str, Any], load: Callable[[str], bytes]) -> ModelMessage:
    if not isinstance(payload, dict):
        raise ImageStorageError("Invalid stored image message")
    manifest = payload.pop(_MANIFEST, None)
    if manifest is not None:
        if not isinstance(manifest, dict):
            raise ImageStorageError("Malformed image storage manifest")
        try:
            if (
                type(manifest["version"]) is not int
                or manifest["version"] != 1
                or not isinstance(manifest["images"], list)
            ):
                raise ImageStorageError("Unsupported image storage version")
            seen = set()
            for entry in manifest["images"]:
                position = (entry["part"], entry["item"])
                if position in seen:
                    raise ImageStorageError("Duplicate image position")
                seen.add(position)
                value = _slot(payload, entry)
                if value["data"] != {"assistantmd_image": entry["digest"]}:
                    raise ImageStorageError("Image manifest does not match content")
                value["data"] = load(entry["digest"])
        except (KeyError, IndexError, TypeError) as exc:
            raise ImageStorageError("Malformed image storage manifest") from exc
    try:
        return _ADAPTER.validate_python(payload)
    except ValidationError:
        raise ImageStorageError(
            "Invalid stored image message after hydration"
        ) from None


def decode_message(
    conn: sqlite3.Connection,
    owner: ImageOwner,
    encoded: str,
    *,
    image_cache: dict[str, bytes] | None = None,
) -> ModelMessage:
    """Hydrate only images linked to this exact durable owner."""

    cache = image_cache if image_cache is not None else {}

    def load(digest: str) -> bytes:
        cursor = conn.cursor()
        cursor.row_factory = None
        owned = cursor.execute(
            """SELECT 1 FROM chat_image_blobs AS blob
            JOIN chat_image_owners AS owned USING (vault_name,digest)
            WHERE owned.vault_name=? AND owned.session_id=? AND owned.owner_kind=?
                AND owned.owner_key=? AND owned.digest=?""",
            (*owner.parameters, digest),
        ).fetchone()
        if owned is None:
            raise ImageStorageError(
                "Image original is missing or not owned by this record"
            )
        if digest not in cache:
            row = cursor.execute(
                "SELECT data FROM chat_image_blobs WHERE vault_name=? AND digest=?",
                (owner.vault_name, digest),
            ).fetchone()
            if row is None:
                raise ImageStorageError("Image original disappeared during hydration")
            cache[digest] = bytes(row[0])
        return cache[digest]

    if _MANIFEST not in encoded:
        return _ADAPTER.validate_json(encoded)
    return _resolve(json.loads(encoded), load)


def metadata_message(encoded: str) -> ModelMessage:
    """Build a text/protocol projection without opening image BLOBs; never replay it."""
    if _MANIFEST not in encoded:
        return _ADAPTER.validate_json(encoded)
    return _resolve(json.loads(encoded), lambda digest: b"")


def encode_messages(
    conn: sqlite3.Connection, owner: ImageOwner, messages: list[ModelMessage]
) -> str:
    return (
        "["
        + ",".join(encode_message(conn, owner, message) for message in messages)
        + "]"
    )


def decode_messages(
    conn: sqlite3.Connection, owner: ImageOwner, encoded: str
) -> list[ModelMessage]:
    if _MANIFEST not in encoded:
        return _LIST_ADAPTER.validate_json(encoded)
    payloads = json.loads(encoded)
    if not isinstance(payloads, list):
        raise ImageStorageError("Invalid stored image history")
    cache: dict[str, bytes] = {}
    return [
        decode_message(conn, owner, json.dumps(payload), image_cache=cache)
        for payload in payloads
    ]


def copy_owner(
    conn: sqlite3.Connection, source: ImageOwner, target: ImageOwner
) -> None:
    """Acquire independent ownership within the same vault without reading images."""
    if source.vault_name != target.vault_name:
        raise ImageStorageError("Cannot share images across vaults")
    conn.execute(
        """INSERT INTO chat_image_owners
        (vault_name,session_id,owner_kind,owner_key,digest)
        SELECT ?,?,?,?,digest FROM chat_image_owners
        WHERE vault_name=? AND session_id=? AND owner_kind=? AND owner_key=?""",
        (*target.parameters, *source.parameters),
    )
