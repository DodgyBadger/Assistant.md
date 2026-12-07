"""Decode image bytes before handing them to models or import extractors."""

from __future__ import annotations

from contextlib import ExitStack
from io import BytesIO
from mimetypes import guess_type
from os import fstat
from pathlib import Path
from typing import BinaryIO

from PIL import Image
from pydantic_ai import BinaryContent

from core.runtime.image_memory import ImageMemoryCapacityError, synchronous_image_work

# Restrict decoding to supported raster formats; do not activate document or
# external-program loaders for a mislabeled image.
_RASTER_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
_HEADER_PROBE_BYTES = 256 * 1024
_IMAGE_PIXEL_BYTES = 8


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
    path: Path, *, maximum_bytes: int, expected_size: int | None = None
) -> bytes:
    """Bound the read itself, including a file growing after its size check."""
    with path.open("rb") as source:
        size = fstat(source.fileno()).st_size
        if maximum_bytes > 0 and size > maximum_bytes:
            raise ImageFileTooLargeError(path, size, maximum_bytes)
        if expected_size is not None and size != expected_size:
            raise ValueError(
                f"Image file '{path.name}' changed while preparing the request. Retry the operation."
            )
        decoded = estimate_image_decode_bytes(source) if expected_size is None else 0
        with synchronous_image_work(
            size, decoded_bytes=decoded, add_originals=expected_size is None
        ):
            data = source.read(size + 1)
            if len(data) != size:
                raise ValueError(
                    f"Image file '{path.name}' changed while being read. Retry the operation."
                )
    return data


def read_image_content(
    image_path: Path,
    *,
    maximum_bytes: int | None = None,
    expected_size: int | None = None,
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
                expected_size=expected_size,
            ),
            media_type=media_type or "application/octet-stream",
        )
    )


def estimate_image_decode_bytes(source: bytes | Path | BinaryIO) -> int:
    """Read headers only; allow two four-byte pixel surfaces during processing."""
    dimensions = _read_image_header(source)
    if dimensions is None:
        return 0
    pixels = dimensions[0] * dimensions[1]
    limit = Image.MAX_IMAGE_PIXELS
    # Validation rejects unsafe images separately, before allocating their pixels.
    return 0 if limit is not None and pixels > limit else pixels * _IMAGE_PIXEL_BYTES


def _read_image_header(source: bytes | Path | BinaryIO) -> tuple[int, int] | None:
    """Estimate dimensions without invoking full-file or allocating image decoders."""
    try:
        if isinstance(source, bytes):
            with BytesIO(source) as stream:
                return _stream_image_dimensions(stream)
        if isinstance(source, Path):
            with source.open("rb") as stream:
                return _stream_image_dimensions(stream)
        return _stream_image_dimensions(source)
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return None


def _stream_image_dimensions(stream: BinaryIO) -> tuple[int, int] | None:
    position = stream.tell()
    try:
        stream.seek(0)
        prefix = stream.read(30)
        if prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
            # Pillow's WebP open creates a decoder and reads the whole source.
            return _webp_dimensions(prefix)
        if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
            # Parsing PNG metadata can inflate compressed chunks before load().
            if len(prefix) >= 24 and prefix[12:16] == b"IHDR":
                return int.from_bytes(prefix[16:20], "big"), int.from_bytes(
                    prefix[20:24], "big"
                )
            return None
        with Image.open(
            BytesIO(prefix + stream.read(_HEADER_PROBE_BYTES - len(prefix))),
            formats=("JPEG", "GIF", "BMP", "TIFF"),
        ) as image:
            return image.size
    finally:
        stream.seek(position)


def _webp_dimensions(prefix: bytes) -> tuple[int, int] | None:
    chunk = prefix[12:16]
    if chunk == b"VP8X" and len(prefix) >= 30:
        return (
            int.from_bytes(prefix[24:27], "little") + 1,
            int.from_bytes(prefix[27:30], "little") + 1,
        )
    if chunk == b"VP8 " and len(prefix) >= 30 and prefix[23:26] == b"\x9d\x01\x2a":
        return (
            int.from_bytes(prefix[26:28], "little") & 0x3FFF,
            int.from_bytes(prefix[28:30], "little") & 0x3FFF,
        )
    if chunk == b"VP8L" and len(prefix) >= 25 and prefix[20] == 0x2F:
        width_height = int.from_bytes(prefix[21:25], "little")
        return (width_height & 0x3FFF) + 1, ((width_height >> 14) & 0x3FFF) + 1
    return None


class InvalidImageError(ValueError):
    """The named image cannot be safely decoded as a complete image."""

    def __init__(self, source: str) -> None:
        super().__init__(
            f"Image '{source}' is corrupt, incomplete, or exceeds safe decoding limits. "
            "Replace it with a valid image and retry."
        )


def validate_image_bytes(data: bytes, *, source: str) -> None:
    """Check structure and decode pixels, preserving the original encoded bytes."""
    estimated = estimate_image_decode_bytes(data)
    with (
        synchronous_image_work(len(data)) as lease,
        ExitStack() as decode,
    ):
        if lease is not None:
            decode.enter_context(lease.decoding(estimated))
        try:
            with Image.open(BytesIO(data), formats=_RASTER_FORMATS) as image:
                # Refuse the warning range too, before allocating decoded pixels.
                # Keep Pillow's own decompression-bomb protections enabled.
                limit = Image.MAX_IMAGE_PIXELS
                if limit is not None and image.width * image.height > limit:
                    raise ValueError("Image exceeds the decoder pixel limit")
                if lease is not None:
                    decode.enter_context(
                        lease.decoding(
                            max(
                                0,
                                image.width * image.height * _IMAGE_PIXEL_BYTES
                                - estimated,
                            )
                        )
                    )
                image.verify()
            # verify() alone does not decode JPEG scan data. Reopen the same bytes
            # and force decoding so truncated files cannot reach the provider.
            with Image.open(BytesIO(data), formats=_RASTER_FORMATS) as image:
                image.load()
        except ImageMemoryCapacityError:
            raise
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
    return _read_image_header(data)
