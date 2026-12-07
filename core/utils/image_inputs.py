"""
Shared helpers for image attachment and tool payloads.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from mimetypes import guess_type
from pathlib import Path
from typing import Any

from pydantic_ai import BinaryContent

from core.chunking.policy import ChunkingPolicy
from core.runtime.image_memory import ImageMemoryLease, synchronous_image_work
from core.settings import get_chunking_max_image_bytes_per_image
from core.utils.hash import hash_bytes, hash_file_bytes
from core.utils.image_validation import (
    ImageFileTooLargeError,
    InvalidImageError,
    estimate_image_decode_bytes,
    read_image_content,
    validate_image_bytes,
)


def format_image_ref_marker(path: str) -> str:
    return f"[IMAGE REF: {path}]"


def format_remote_image_ref_marker(url: str) -> str:
    return f"[REMOTE IMAGE REF: {url}]"


def format_missing_image_marker(ref: str) -> str:
    return f"[MISSING IMAGE: {ref}]"


def format_image_marker(path: str) -> str:
    return f"[IMAGE: {path}]"


def format_image_deduped_marker(name: str) -> str:
    return f"[IMAGE: {name} (deduped)]"


def format_image_non_image_marker(path: str) -> str:
    return f"[NON-IMAGE REF: {path}]"


def format_image_skipped_marker(reason: str, name: str) -> str:
    return f"[IMAGE SKIPPED ({reason}): {name}]"


@dataclass(frozen=True)
class ImageAttachmentDecision:
    marker: str
    image_blob: BinaryContent | None
    warnings: list[str]
    attached: bool
    size_bytes: int
    image_key: str
    image_hash: str | None


@dataclass
class ImageAttachmentBatch:
    """Track only the originals prepared for one deliverable tool or prompt result."""

    lease: ImageMemoryLease | None
    original_bytes: int = 0
    decoded_bytes: int = 0

    def read(
        self,
        path: Path,
        *,
        source: str,
        size: int,
        maximum_bytes: int,
        seen_image_hashes: set[str] | None = None,
    ) -> tuple[BinaryContent, str | None] | None:
        if maximum_bytes > 0 and size > maximum_bytes:
            raise ImageFileTooLargeError(path, size, maximum_bytes)
        if self.lease is not None:
            self.lease.ensure(size, add_originals=True)

        blob: BinaryContent | None = None
        keep_original = False
        try:
            blob = read_image_content(
                path, maximum_bytes=maximum_bytes, expected_size=size
            )
            image_hash = (
                hash_bytes(blob.data, length=None)
                if seen_image_hashes is not None
                else None
            )
            if seen_image_hashes is not None and image_hash in seen_image_hashes:
                return None
            validate_image_bytes(blob.data, source=source)
            self.decoded_bytes = max(
                self.decoded_bytes, estimate_image_decode_bytes(blob.data)
            )
            self.original_bytes += size
            keep_original = True
            return blob, image_hash
        finally:
            if not keep_original and self.lease is not None:
                blob = None
                self.lease.discard_originals(size)


@contextmanager
def image_attachment_batch() -> Iterator[ImageAttachmentBatch]:
    """Release every local original if the complete attachment result is abandoned."""
    with synchronous_image_work() as lease:
        batch = ImageAttachmentBatch(lease)
        keep_batch = False
        try:
            yield batch
            if lease is not None and batch.decoded_bytes:
                lease.ensure(0, decoded_bytes=batch.decoded_bytes)
            keep_batch = True
        finally:
            if not keep_batch and lease is not None and batch.original_bytes:
                lease.discard_originals(batch.original_bytes)


def evaluate_image_attachment(
    *,
    image_path: Path,
    attachments: ImageAttachmentBatch,
    policy: ChunkingPolicy,
    images_policy: str,
    supports_vision: bool | None,
    seen_images: set[str],
    seen_image_hashes: set[str],
    attached_count: int,
    attached_bytes: int,
) -> ImageAttachmentDecision:
    image_key = str(image_path)
    image_name = image_path.name

    def skip(marker: str, warning: str | None = None) -> ImageAttachmentDecision:
        return ImageAttachmentDecision(
            marker=marker,
            image_blob=None,
            warnings=[warning] if warning else [],
            attached=False,
            size_bytes=0,
            image_key=image_key,
            image_hash=None,
        )

    if image_key in seen_images:
        return skip(format_image_deduped_marker(image_name))

    size = image_path.stat().st_size
    maximum = policy.max_image_bytes_per_image
    if maximum > 0 and size > maximum:
        return skip(
            format_image_skipped_marker("too large", image_name),
            str(ImageFileTooLargeError(image_path, size, maximum)),
        )
    media_type, _ = guess_type(image_path)
    if media_type is None or not media_type.startswith("image/"):
        return skip(
            format_image_non_image_marker(image_path.as_posix()),
            f"Input image resolved to non-image '{image_path.as_posix()}'.",
        )
    if (
        policy.max_images_per_prompt > 0
        and attached_count >= policy.max_images_per_prompt
    ):
        return skip(
            format_image_skipped_marker("count limit", image_name),
            "Skipped image due to max_images_per_prompt limit.",
        )
    if (
        policy.max_image_bytes_total > 0
        and attached_bytes + size > policy.max_image_bytes_total
    ):
        return skip(
            format_image_skipped_marker("byte budget", image_name),
            "Skipped image due to max_image_bytes_total limit.",
        )
    if supports_vision is False or images_policy == "ignore":
        return skip(format_image_ref_marker(image_path.as_posix()))
    if seen_image_hashes and (
        hash_file_bytes(image_path, length=None, expected_size=size)
        in seen_image_hashes
    ):
        return skip(format_image_deduped_marker(image_name))

    try:
        candidate = attachments.read(
            image_path,
            source=image_path.as_posix(),
            size=size,
            maximum_bytes=maximum,
            seen_image_hashes=seen_image_hashes,
        )
    except ImageFileTooLargeError as exc:
        return skip(format_image_skipped_marker("too large", image_name), str(exc))
    except InvalidImageError as exc:
        return skip(
            format_image_skipped_marker("invalid image", image_path.as_posix()),
            str(exc),
        )
    if candidate is None:
        return skip(format_image_deduped_marker(image_name))
    image_blob, image_hash = candidate

    return ImageAttachmentDecision(
        marker=format_image_marker(image_path.as_posix()),
        image_blob=image_blob,
        warnings=[],
        attached=True,
        size_bytes=size,
        image_key=image_key,
        image_hash=image_hash,
    )


@dataclass(frozen=True)
class ImageToolPayload:
    note: str
    image_blob: BinaryContent
    metadata: dict[str, Any]


def build_image_tool_payload(
    *,
    image_path: Path,
    vault_path: str,
) -> ImageToolPayload:
    relative_path = image_path.resolve().relative_to(Path(vault_path).resolve())
    relative_display = relative_path.as_posix()
    with image_attachment_batch() as attachments:
        candidate = attachments.read(
            image_path,
            source=relative_display,
            size=image_path.stat().st_size,
            maximum_bytes=get_chunking_max_image_bytes_per_image(),
        )
        assert candidate is not None
        image_blob, _ = candidate
        note = f"Attached image from '{relative_display}'. Use this image to answer the user's request."
        metadata = {
            "filepath": relative_display,
            "media_type": image_blob.media_type,
            "size_bytes": len(image_blob.data),
        }
        return ImageToolPayload(note=note, image_blob=image_blob, metadata=metadata)
