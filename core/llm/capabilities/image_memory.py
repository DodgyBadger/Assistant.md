"""Keep image memory reservations over model/tool rounds and nested agent runs."""

from typing import Any

from pydantic_ai import AgentRunResult
from pydantic_ai.capabilities import AbstractCapability, WrapRunHandler
from pydantic_ai.messages import BinaryContent, ModelMessage
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext

from core.chat.image_storage import image_slots
from core.logger import UnifiedLogger
from core.runtime.image_memory import ImageMemoryLease, _current_lease
from core.runtime.state import get_runtime_context

logger = UnifiedLogger(tag="image-memory")


def history_image_bytes(messages: list[ModelMessage]) -> int:
    return sum(
        len(image.data) for message in messages for _, _, image in image_slots(message)
    )


class ImageMemoryCapability(AbstractCapability[Any]):
    async def wrap_run(
        self, ctx: RunContext[Any], *, handler: WrapRunHandler
    ) -> AgentRunResult[Any]:
        supplied = getattr(ctx.deps, "image_memory_lease", None)
        prompt_bytes = (
            sum(
                len(item.data)
                for item in (ctx.prompt or [])
                if isinstance(item, BinaryContent) and item.is_image
            )
            if not isinstance(ctx.prompt, str)
            else 0
        )
        required = history_image_bytes(list(ctx.messages)) + prompt_bytes
        if isinstance(supplied, ImageMemoryLease):
            lease = supplied
            owns_lease = False
        else:
            lease = await get_runtime_context().image_memory.acquire(required)
            owns_lease = True
        token = _current_lease.set(lease)
        try:
            if owns_lease:
                lease.ensure(required)
            return await handler()
        finally:
            _current_lease.reset(token)
            if owns_lease:
                lease.close()

    async def before_model_request(
        self, ctx: RunContext[Any], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        lease = _current_lease.get()
        if lease is None:
            raise RuntimeError("Image memory reservation is missing")
        required = max(
            history_image_bytes(list(ctx.messages)),
            history_image_bytes(request_context.messages),
        )
        lease.ensure(required)
        logger.set_sinks(["validation"]).info(
            "Image memory admitted",
            data={
                "event": "image_memory_admitted",
                "original_bytes": required,
                "decoded_bytes": lease.decoded_bytes,
                "reserved_bytes": lease.reserved_bytes,
            },
        )
        return request_context
