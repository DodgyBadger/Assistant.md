"""Process-local, weighted admission for image-bearing model runs."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from core.logger import UnifiedLogger

logger = UnifiedLogger(tag="image-memory")


def _observe(event: str, **fields: int | str) -> None:
    from core.runtime.execution_tasks import get_current_execution_task

    task = get_current_execution_task()
    logger.set_sinks(["validation"]).info(
        event,
        data={"event": event, "task_id": task.task_id if task else None, **fields},
    )


_MIB = 1024 * 1024
# A measured working allowance, not a provider billing estimate or RSS promise.
_SERIALIZATION_FACTOR = 10
_RUN_HEADROOM = 128 * _MIB
_current_lease: ContextVar[ImageMemoryLease | None] = ContextVar(
    "image_memory_lease", default=None
)


class ImageMemoryCapacityError(ValueError):
    """The selected image workload cannot currently fit the configured allowance."""

    def __init__(self, *, reason: str, required: int, capacity: int) -> None:
        description = {
            "workload_too_large": "request exceeds the budget",
            "nested_run_capacity": "other image work is using the budget",
            "queue_full": "too much image work is already waiting",
            "capacity_wait_timeout": "timed out waiting for image capacity",
            "run_growth_capacity": "additional images exceed available capacity",
        }[reason]
        self.reason = reason
        self.required_bytes = required
        self.capacity_bytes = capacity
        super().__init__(
            f"Image workload needs about {required / _MIB:.1f} MiB of working allowance; "
            f"the shared image budget is {capacity / _MIB:.1f} MiB ({description}). "
            "Compact the conversation or use fewer images, wait for other image work to finish, "
            "or increase image_memory_budget_mb if the container has enough memory."
        )


def _limit() -> int:
    from core.settings import get_image_memory_budget_bytes

    return get_image_memory_budget_bytes()


def _working_bytes(original_bytes: int) -> int:
    return (
        _RUN_HEADROOM + original_bytes * _SERIALIZATION_FACTOR
        if original_bytes > 0
        else 0
    )


@dataclass(eq=False)
class ImageMemoryLease:
    budget: ImageMemoryBudget
    original_bytes: int
    reserved_bytes: int
    active: bool = True

    def ensure(self, original_bytes: int) -> None:
        """Grow without waiting while existing images remain held by this run."""
        self.budget.grow(self, original_bytes)

    def close(self) -> None:
        self.budget.release(self)


class ImageMemoryBudget:
    """Share one allowance; bounded waits permit smaller/lightweight work to proceed."""

    def __init__(self, limit: Callable[[], int] = _limit) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._used = 0
        self._waiters: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}

    async def acquire(
        self, original_bytes: int, *, wait_seconds: float = 30
    ) -> ImageMemoryLease:
        if original_bytes < 0:
            raise ValueError("Image bytes cannot be negative")
        required = _working_bytes(original_bytes)
        event = asyncio.Event()
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(wait_seconds):
                while True:
                    with self._lock:
                        capacity = self._limit()
                        if required > capacity:
                            raise ImageMemoryCapacityError(
                                reason="workload_too_large",
                                required=required,
                                capacity=capacity,
                            )
                        if required == 0 or self._used + required <= capacity:
                            self._used += required
                            return ImageMemoryLease(self, original_bytes, required)
                        parent = _current_lease.get()
                        if parent is not None and parent.active:
                            raise ImageMemoryCapacityError(
                                reason="nested_run_capacity",
                                required=required,
                                capacity=capacity,
                            )
                        if event not in self._waiters and len(self._waiters) >= 64:
                            raise ImageMemoryCapacityError(
                                reason="queue_full",
                                required=required,
                                capacity=capacity,
                            )
                        event.clear()
                        self._waiters[event] = loop
                        _observe("image_memory_waiting", required_bytes=required)
                    await event.wait()
        except TimeoutError:
            raise ImageMemoryCapacityError(
                reason="capacity_wait_timeout",
                required=required,
                capacity=self._limit(),
            ) from None
        finally:
            with self._lock:
                self._waiters.pop(event, None)

    def grow(self, lease: ImageMemoryLease, original_bytes: int) -> None:
        with self._lock:
            if not lease.active:
                raise RuntimeError("Image memory reservation is closed")
            if original_bytes <= lease.original_bytes:
                return
            required = _working_bytes(original_bytes)
            increase = required - lease.reserved_bytes
            capacity = self._limit()
            if required > capacity or self._used + increase > capacity:
                raise ImageMemoryCapacityError(
                    reason="run_growth_capacity", required=required, capacity=capacity
                )
            self._used += increase
            lease.original_bytes = original_bytes
            lease.reserved_bytes = required

    def release(self, lease: ImageMemoryLease) -> None:
        with self._lock:
            if not lease.active:
                return
            lease.active = False
            self._used -= lease.reserved_bytes
            if lease.reserved_bytes:
                _observe("image_memory_released", reserved_bytes=lease.reserved_bytes)
            for event, loop in self._waiters.items():
                if not loop.is_closed():
                    loop.call_soon_threadsafe(event.set)
