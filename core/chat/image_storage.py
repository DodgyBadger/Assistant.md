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
from core.utils.messages import (
    LEGACY_RETRY_PART_KIND,
    validate_model_message_json,
    validate_model_message_payload,
)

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


def image_slots(message: ModelMessage) -> list[tuple[int, int | None, BinaryContent]]:
    """Enumerate native image occurrences in replay-visible content positions."""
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
    slots = image_slots(message)
    if not slots:
        return _ADAPTER.dump_json(message).decode()
    if not conn.in_transaction:
        raise ImageStorageError("Image persistence requires an owning transaction")
    exclusions = _image_exclusions(slots)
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
        return validate_model_message_payload(payload)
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
        return validate_model_message_json(encoded)
    return _resolve(json.loads(encoded), load)


def metadata_message(encoded: str) -> ModelMessage:
    """Build a text/protocol projection without opening image BLOBs; never replay it."""
    if _MANIFEST not in encoded:
        return _project_native(validate_model_message_json(encoded))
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
    if _MANIFEST not in encoded and f'"{LEGACY_RETRY_PART_KIND}"' not in encoded:
        return _LIST_ADAPTER.validate_json(encoded)
    payloads = json.loads(encoded)
    if not isinstance(payloads, list):
        raise ImageStorageError("Invalid stored image history")
    cache: dict[str, bytes] = {}
    return [
        decode_message(conn, owner, json.dumps(payload), image_cache=cache)
        for payload in payloads
    ]


@dataclass(frozen=True)
class ImageHistoryProjection:
    """Text/protocol view and original-size accounting; never use for model replay."""

    message: ModelMessage
    estimated_tokens: int
    image_bytes: int


def _image_exclusions(
    slots: list[tuple[int, int | None, BinaryContent]],
) -> dict[str, Any]:
    exclusions: dict[str, Any] = {"parts": {}}
    for part, item, _image in slots:
        excluded = exclusions["parts"].setdefault(part, {"content": {}})
        if item is None:
            excluded["content"] = {"data"}
        else:
            excluded["content"][item] = {"data"}
    return exclusions


def message_payload_with_image_bytes(message: ModelMessage) -> dict[str, Any]:
    """Keep JSON field semantics while sharing original immutable image buffers.

    This host-only projection is for selection/reconstruction, not JSON export.
    Image data is deliberately excluded before serialization to avoid base64 copies.
    """
    slots = image_slots(message)
    payload = _ADAPTER.dump_python(
        message, mode="json", exclude=_image_exclusions(slots)
    )
    if not isinstance(payload, dict):
        raise TypeError("Expected a native message dictionary")
    for part, item, image in slots:
        content = payload["parts"][part]["content"]
        value = content if item is None else content[item]
        value["data"] = image.data
    return payload


def _project_native(message: ModelMessage) -> ModelMessage:
    slots = image_slots(message)
    if not slots:
        return message
    payload = _ADAPTER.dump_python(
        message, mode="json", exclude=_image_exclusions(slots)
    )
    for part, item, _image in slots:
        content = payload["parts"][part]["content"]
        value = content if item is None else content[item]
        value["data"] = b""
    return validate_model_message_payload(payload)


def inspect_message(
    conn: sqlite3.Connection, owner: ImageOwner, encoded: str
) -> ImageHistoryProjection:
    """Read owned lengths/dimensions, without reading converted image originals."""
    from core.utils.history_tokens import estimate_history_tokens, estimate_image_tokens

    if _MANIFEST not in encoded:
        native = validate_model_message_json(encoded)
        return ImageHistoryProjection(
            _project_native(native),
            estimate_history_tokens([native]),
            sum(len(image.data) for _, _, image in image_slots(native)),
        )
    original_bytes = 0
    token_adjustment = 0

    def metadata(digest: str) -> bytes:
        nonlocal original_bytes, token_adjustment
        cursor = conn.cursor()
        cursor.row_factory = None
        row = cursor.execute(
            """SELECT blob.byte_length, blob.width, blob.height
            FROM chat_image_blobs AS blob JOIN chat_image_owners AS owned USING (vault_name,digest)
            WHERE owned.vault_name=? AND owned.session_id=? AND owned.owner_kind=?
                AND owned.owner_key=? AND owned.digest=?""",
            (*owner.parameters, digest),
        ).fetchone()
        if row is None:
            raise ImageStorageError(
                "Image metadata is missing or not owned by this record"
            )
        original_bytes += int(row[0])
        dimensions = (
            (int(row[1]), int(row[2]))
            if row[1] is not None and row[2] is not None
            else None
        )
        token_adjustment += estimate_image_tokens(dimensions) - estimate_image_tokens(
            None
        )
        return b""

    message = _resolve(json.loads(encoded), metadata)
    return ImageHistoryProjection(
        message, estimate_history_tokens([message]) + token_adjustment, original_bytes
    )


def _fingerprint_shape(message: ModelMessage, images: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        to_json(
            {"message": _ADAPTER.dump_python(message, mode="json"), "images": images}
        )
    ).hexdigest()


def native_fingerprint(message: ModelMessage) -> str:
    """Fingerprint already-loaded native semantics without encoding image bytes."""
    images = [
        {"part": part, "item": item, "digest": hashlib.sha256(image.data).hexdigest()}
        for part, item, image in image_slots(message)
    ]
    return _fingerprint_shape(_project_native(message), images)


def metadata_fingerprint(encoded: str) -> str:
    """Compare native message semantics using full image digests, without BLOB reads."""
    payload = json.loads(encoded)
    manifest = payload.get(_MANIFEST) if isinstance(payload, dict) else None
    if manifest is None:
        return native_fingerprint(validate_model_message_json(encoded))
    message = _resolve(payload, lambda digest: b"")
    images = sorted(
        manifest["images"],
        key=lambda entry: (
            entry["part"],
            -1 if entry["item"] is None else entry["item"],
        ),
    )
    return _fingerprint_shape(message, images)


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


def copy_message_image_ownership(
    conn: sqlite3.Connection, source: ImageOwner, target: ImageOwner, encoded: str
) -> None:
    """Share just the originals referenced by this stored message."""
    if source.vault_name != target.vault_name or source.session_id != target.session_id:
        raise ImageStorageError("Checkpoint images must come from the same chat")
    if _MANIFEST not in encoded:
        return
    manifest = json.loads(encoded).get(_MANIFEST)
    if manifest is None:
        return
    for digest in {entry["digest"] for entry in manifest["images"]}:
        if (
            conn.execute(
                """
            SELECT 1 FROM chat_image_owners
            WHERE vault_name=? AND session_id=? AND owner_kind=? AND owner_key=? AND digest=?
            """,
                (*source.parameters, digest),
            ).fetchone()
            is None
        ):
            raise ImageStorageError("Checkpoint source no longer owns its image")
        conn.execute(
            """
            INSERT OR IGNORE INTO chat_image_owners
            (vault_name,session_id,owner_kind,owner_key,digest) VALUES (?,?,?,?,?)
            """,
            (*target.parameters, digest),
        )


IMAGE_REMOVED_NOTICE = (
    "[IMAGE REMOVED] The original was deliberately removed from chat history by "
    "image cleanup and is no longer available in this history. If needed, read it "
    "again from the vault or ask the user to upload it again."
)


@dataclass(frozen=True)
class ExpiredImageReferences:
    encoded: str
    occurrences: int
    digests: set[str]
    changed_parts: set[tuple[int, int]]


def expire_image_references(
    encoded: str, digests: set[str], *, removed_at: str
) -> ExpiredImageReferences:
    """Replace owned image occurrences with durable notices without reading originals."""
    if _MANIFEST not in encoded:
        return ExpiredImageReferences(encoded, 0, set(), set())
    parsed = json.loads(encoded)
    payloads = parsed if isinstance(parsed, list) else [parsed]
    removed = 0
    removed_digests: set[str] = set()
    changed_parts: set[tuple[int, int]] = set()
    for message_index, payload in enumerate(payloads):
        if not isinstance(payload, dict) or _MANIFEST not in payload:
            continue
        manifest = payload[_MANIFEST]
        if (
            not isinstance(manifest, dict)
            or type(manifest.get("version")) is not int
            or manifest["version"] != 1
            or not isinstance(manifest.get("images"), list)
        ):
            raise ImageStorageError("Invalid image manifest during cleanup")
        retained = []
        tombstones = list(manifest.get("removed_images", []))
        for entry in manifest["images"]:
            if entry["digest"] not in digests:
                retained.append(entry)
                continue
            value = _slot(payload, entry)
            if value["data"] != {"assistantmd_image": entry["digest"]}:
                raise ImageStorageError("Image manifest does not match content")
            part = payload["parts"][entry["part"]]
            if part["part_kind"] == "file":
                payload["parts"][entry["part"]] = {
                    "part_kind": "text",
                    "content": IMAGE_REMOVED_NOTICE,
                }
            elif entry["item"] is None:
                part["content"] = IMAGE_REMOVED_NOTICE
            else:
                part["content"][entry["item"]] = IMAGE_REMOVED_NOTICE
            tombstones.append({**entry, "removed_at": removed_at})
            removed += 1
            removed_digests.add(entry["digest"])
            changed_parts.add((message_index, entry["part"]))
        manifest["images"] = retained
        if tombstones:
            manifest["removed_images"] = tombstones
    return ExpiredImageReferences(
        to_json(parsed).decode() if removed else encoded,
        removed,
        removed_digests,
        changed_parts,
    )
