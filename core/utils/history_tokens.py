"""Local history estimates without serializing binary attachments into text."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic_ai.messages import (
    BinaryContent,
    FilePart,
    ImageUrl,
    ModelMessage,
    NativeToolReturnPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai_harness.compaction import (
    estimate_token_count as estimate_message_text_tokens,
)

from core.utils.image_validation import read_image_dimensions
from core.utils.tokens import estimate_token_count

# A provider-independent budgeting heuristic, not a billing estimate or upper
# bound. Keep it independent of compressed byte size and old response usage.
_MIN_IMAGE_TOKENS = 512
_MAX_IMAGE_TOKENS = 8192
_UNKNOWN_IMAGE_TOKENS = 4096
_PIXELS_PER_TOKEN = 512


def estimate_history_tokens(messages: Sequence[ModelMessage]) -> int:
    """Estimate the supplied history itself, including after compaction rewrites."""
    tokens = estimate_message_text_tokens(messages, tokenizer=estimate_token_count)
    for message in messages:
        for part in message.parts:
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                tokens += sum(_image_tokens(item) for item in part.content)
            elif isinstance(part, ToolReturnPart | NativeToolReturnPart):
                tokens += sum(_image_tokens(item) for item in part.files)
            elif isinstance(part, FilePart):
                tokens += _image_tokens(part.content)
    return tokens


def _image_tokens(content: object) -> int:
    if isinstance(content, ImageUrl):
        # Never fetch remote images to calculate local context status.
        return _UNKNOWN_IMAGE_TOKENS
    if not isinstance(content, BinaryContent) or not content.is_image:
        return 0
    dimensions = read_image_dimensions(content.data)
    return estimate_image_tokens(dimensions)


def estimate_image_tokens(dimensions: tuple[int, int] | None) -> int:
    """Budget a visual occurrence from stored dimensions without reading image data."""
    if dimensions is None:
        # Legacy persisted images can predate validation at admission.
        return _UNKNOWN_IMAGE_TOKENS
    width, height = dimensions
    tokens = (width * height + _PIXELS_PER_TOKEN - 1) // _PIXELS_PER_TOKEN
    return min(_MAX_IMAGE_TOKENS, max(_MIN_IMAGE_TOKENS, tokens))
