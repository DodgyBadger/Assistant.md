"""Decode image bytes before handing them to models or import extractors."""

from __future__ import annotations

from io import BytesIO
from mimetypes import guess_type
from os import fstat
from pathlib import Path
from typing import BinaryIO

from PIL import Image
from pydantic_ai import BinaryContent

from core.runtime.image_memory import synchronous_image_work

# Restrict decoding to supported raster formats; do not activate document or
# external-program loaders for a mislabeled image.
_RASTER_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")


class ImageFileTooLargeError(ValueError):
    """A source exceeds the configured encoded-image size before decoding."""

    def __init__(self, path: Path, size_bytes: int, maximum_bytes: int) -> None:
        self.size_bytes = size_bytes
        self.maximum_bytes = maximum_bytes
        super().__init__(
            f"Image '{path.name}' is too large ({size_bytes} bytes). "
            f"Maximum per image is {maximum_bytes} bytes; use a smaller image "
            "or adjust chunking_max_image_mb_per_image."
        )


def read_image_file(
    path: Path, *, maximum_bytes: int, already_reserved: bool = False
) -> bytes:
    """Bound the read itself, including a file growing after its size check."""
    with path.open("rb") as source:
        size = fstat(source.fileno()).st_size
        if maximum_bytes > 0 and size > maximum_bytes:
            raise ImageFileTooLargeError(path, size, maximum_bytes)
        decoded = estimate_image_decode_bytes(source)
        with synchronous_image_work(
            size, decoded_bytes=decoded, add_originals=not already_reserved
        ):
            data = source.read(maximum_bytes + 1 if maximum_bytes > 0 else -1)
    if maximum_bytes > 0 and len(data) > maximum_bytes:
        raise ImageFileTooLargeError(path, len(data), maximum_bytes)
    return data


def read_image_content(
    image_path: Path,
    *,
    maximum_bytes: int | None = None,
    already_reserved: bool = False,
) -> BinaryContent:
    """Apply the shared source bound before constructing native image content."""
    if maximum_bytes is None:
        from core.settings import get_chunking_max_image_bytes_per_image

        maximum_bytes = get_chunking_max_image_bytes_per_image()
    media_type, _ = guess_type(image_path)
    return BinaryContent.narrow_type(
        BinaryContent(
            data=read_image_file(
                image_path,
                maximum_bytes=maximum_bytes,
                already_reserved=already_reserved,
            ),
            media_type=media_type or "application/octet-stream",
        )
    )


def estimate_image_decode_bytes(source: bytes | Path | BinaryIO) -> int:
    """Read headers only; allow two four-byte pixel surfaces during processing."""
    position = None if isinstance(source, bytes | Path) else source.tell()
    try:
        with Image.open(
            BytesIO(source) if isinstance(source, bytes) else source,
            formats=_RASTER_FORMATS,
        ) as image:
            limit = Image.MAX_IMAGE_PIXELS
            if limit is not None and image.width * image.height > limit:
                return 0  # Validation reports unsafe images without decoding them.
            return image.width * image.height * 8
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return 0
    finally:
        if position is not None and not isinstance(source, bytes | Path):
            source.seek(position)


class InvalidImageError(ValueError):
    """The named image cannot be safely decoded as a complete image."""

    def __init__(self, source: str) -> None:
        super().__init__(
            f"Image '{source}' is corrupt, incomplete, or exceeds safe decoding limits. "
            "Replace it with a valid image and retry."
        )


def validate_image_bytes(data: bytes, *, source: str) -> None:
    """Check structure and decode pixels, preserving the original encoded bytes."""
    with synchronous_image_work(
        len(data), decoded_bytes=estimate_image_decode_bytes(data)
    ):
        try:
            with Image.open(BytesIO(data), formats=_RASTER_FORMATS) as image:
                # Refuse the warning range too, before allocating decoded pixels.
                # Keep Pillow's own decompression-bomb protections enabled.
                limit = Image.MAX_IMAGE_PIXELS
                if limit is not None and image.width * image.height > limit:
                    raise ValueError("Image exceeds the decoder pixel limit")
                image.verify()
            # verify() alone does not decode JPEG scan data. Reopen the same bytes
            # and force decoding so truncated files cannot reach the provider.
            with Image.open(BytesIO(data), formats=_RASTER_FORMATS) as image:
                image.load()
        except (
            OSError,
            ValueError,
            SyntaxError,
            EOFError,
            Image.DecompressionBombError,
        ) as exc:
            raise InvalidImageError(source) from exc


def read_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read headers without decoding pixels; tolerate unreadable historical files."""
    try:
        with Image.open(BytesIO(data), formats=_RASTER_FORMATS) as image:
            return image.size
    except (
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        Image.DecompressionBombError,
    ):
        return None
