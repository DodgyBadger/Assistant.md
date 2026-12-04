"""Decode image bytes before handing them to models or import extractors."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

# Restrict decoding to supported raster formats; do not activate document or
# external-program loaders for a mislabeled image.
_RASTER_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")


class InvalidImageError(ValueError):
    """The named image cannot be safely decoded as a complete image."""

    def __init__(self, source: str) -> None:
        super().__init__(
            f"Image '{source}' is corrupt, incomplete, or exceeds safe decoding limits. "
            "Replace it with a valid image and retry."
        )


def validate_image_bytes(data: bytes, *, source: str) -> None:
    """Check structure and decode pixels, preserving the original encoded bytes."""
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
