"""Process-local, weighted admission for image-bearing model runs."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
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


class ImageMaintenanceBusy(RuntimeError):
    """Image maintenance requires all resident image work to finish first."""


class ImageMemoryCapacityError(ValueError):
    """The selected image workload cannot currently fit the configured allowance."""

    def __init__(self, *, reason: str, required: int, capacity: int) -> None:
        description = {
            "workload_too_large": "request exceeds the budget",
            "nested_run_capacity": "other image work is using the budget",
            "queue_full": "too much image work is already waiting",
            "capacity_wait_timeout": "timed out waiting for image capacity",
            "run_growth_capacity": "additional image processing exceeds available capacity",
            "capacity_busy": "other image work is using the budget",
        }[reason]
        self.reason = reason
        self.required_bytes = required
        self.capacity_bytes = capacity
        super().__init__(
            f"Image workload needs about {required / _MIB:.1f} MiB of working allowance; "
            f"the shared image budget is {capacity / _MIB:.1f} MiB ({description}). "
            "Use fewer images or lower-resolution copies, compact retained image history, "
            "wait for other image work to finish, "
            "or increase image_memory_budget_mb if the container has enough memory."
        )


def _limit() -> int:
    from core.settings import get_image_memory_budget_bytes

    return get_image_memory_budget_bytes()


def _working_bytes(original_bytes: int, decoded_bytes: int = 0) -> int:
    return (
        _RUN_HEADROOM + original_bytes * _SERIALIZATION_FACTOR + decoded_bytes
        if original_bytes > 0 or decoded_bytes > 0
        else 0
    )


@dataclass(eq=False)
class ImageMemoryLease:
    budget: ImageMemoryBudget
    original_bytes: int
    reserved_bytes: int
    active: bool = True
    decoded_bytes: int = 0
    _active_decode_bytes: int = 0
    _holds: int = 0
    _closing: bool = False

    def ensure(
        self,
        original_bytes: int,
        *,
        decoded_bytes: int = 0,
        add_originals: bool = False,
    ) -> None:
        """Grow without waiting while existing images remain held by this run."""
        self.budget.grow(
            self,
            original_bytes,
            decoded_bytes=decoded_bytes,
            add_originals=add_originals,
        )

    @contextmanager
    def decoding(self, decoded_bytes: int) -> Iterator[None]:
        """Account for overlapping decoders using the same model lease."""
        self.budget.change_active_decode(self, decoded_bytes)
        try:
            yield
        finally:
            self.budget.change_active_decode(self, -decoded_bytes)

    def discard_originals(self, original_bytes: int) -> None:
        """Release bytes added for a candidate that was discarded."""
        self.budget.discard_originals(self, original_bytes)

    def close(self) -> None:
        self.budget.release(self)

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Keep an in-flight synchronous operation accounted after caller cancellation."""
        self.budget.retain(self)
        try:
            yield
        finally:
            self.budget.unretain(self)


class ImageMemoryBudget:
    """Share one allowance; bounded waits permit smaller/lightweight work to proceed."""

    def __init__(self, limit: Callable[[], int] = _limit) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._used = 0
        self._maintenance = False
        self._waiters: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}

    async def acquire(
        self, original_bytes: int, *, decoded_bytes: int = 0, wait_seconds: float = 30
    ) -> ImageMemoryLease:
        if original_bytes < 0 or decoded_bytes < 0:
            raise ValueError("Image bytes cannot be negative")
        required = _working_bytes(original_bytes, decoded_bytes)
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
                        if not self._maintenance and (
                            required == 0 or self._used + required <= capacity
                        ):
                            self._used += required
                            return ImageMemoryLease(
                                self,
                                original_bytes,
                                required,
                                decoded_bytes=decoded_bytes,
                            )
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

    def acquire_sync(
        self, original_bytes: int = 0, *, decoded_bytes: int = 0
    ) -> ImageMemoryLease:
        """Admit worker work without blocking an event loop or its awaiting parent."""
        if original_bytes < 0 or decoded_bytes < 0:
            raise ValueError("Image bytes cannot be negative")
        required = _working_bytes(original_bytes, decoded_bytes)
        with self._lock:
            capacity = self._limit()
            if required and (
                self._maintenance
                or required > capacity
                or self._used + required > capacity
            ):
                raise ImageMemoryCapacityError(
                    reason=(
                        "workload_too_large" if required > capacity else "capacity_busy"
                    ),
                    required=required,
                    capacity=capacity,
                )
            self._used += required
            return ImageMemoryLease(
                self, original_bytes, required, decoded_bytes=decoded_bytes
            )

    def grow(
        self,
        lease: ImageMemoryLease,
        original_bytes: int,
        *,
        decoded_bytes: int = 0,
        add_originals: bool = False,
    ) -> None:
        if original_bytes < 0 or decoded_bytes < 0:
            raise ValueError("Image bytes cannot be negative")
        with self._lock:
            originals = (
                lease.original_bytes + original_bytes
                if add_originals
                else max(original_bytes, lease.original_bytes)
            )
            decoded = max(decoded_bytes, lease.decoded_bytes)
            self._resize_locked(lease, originals, decoded, lease._active_decode_bytes)

    def discard_originals(self, lease: ImageMemoryLease, original_bytes: int) -> None:
        with self._lock:
            if not 0 <= original_bytes <= lease.original_bytes:
                raise RuntimeError("Unbalanced image original reservation")
            self._resize_locked(
                lease,
                lease.original_bytes - original_bytes,
                lease.decoded_bytes,
                lease._active_decode_bytes,
            )

    def change_active_decode(self, lease: ImageMemoryLease, change: int) -> None:
        with self._lock:
            active = lease._active_decode_bytes + change
            if active < 0:
                raise RuntimeError("Unbalanced image decoder reservation")
            self._resize_locked(
                lease, lease.original_bytes, lease.decoded_bytes, active
            )

    def _resize_locked(
        self, lease: ImageMemoryLease, originals: int, decoded: int, active: int
    ) -> None:
        if not lease.active:
            raise RuntimeError("Image memory reservation is closed")
        required = _working_bytes(originals, max(decoded, active))
        increase = required - lease.reserved_bytes
        if increase > 0:
            capacity = self._limit()
            if (
                self._maintenance
                or required > capacity
                or self._used + increase > capacity
            ):
                raise ImageMemoryCapacityError(
                    reason="run_growth_capacity", required=required, capacity=capacity
                )
        self._used += increase
        lease.original_bytes = originals
        lease.decoded_bytes = decoded
        lease._active_decode_bytes = active
        lease.reserved_bytes = required
        if increase > 0:
            _observe(
                "image_memory_grown",
                original_bytes=originals,
                decoded_bytes=max(decoded, active),
                reserved_bytes=required,
            )
        elif increase < 0:
            self._wake_waiters_locked()

    def retain(self, lease: ImageMemoryLease) -> None:
        with self._lock:
            if not lease.active or lease._closing:
                raise RuntimeError("Image memory reservation is closed")
            lease._holds += 1

    def unretain(self, lease: ImageMemoryLease) -> None:
        with self._lock:
            lease._holds -= 1
            if lease._holds == 0 and lease._closing:
                self._release_locked(lease)

    def release(self, lease: ImageMemoryLease) -> None:
        with self._lock:
            if not lease.active:
                return
            lease._closing = True
            if lease._holds == 0:
                self._release_locked(lease)

    @contextmanager
    def maintenance(self) -> Iterator[None]:
        """Exclude new admission without holding a thread lock across database work."""
        with self._lock:
            if self._maintenance or self._used:
                raise ImageMaintenanceBusy(
                    "Wait for active image work to finish, then retry cleanup."
                )
            self._maintenance = True
        try:
            yield
        finally:
            with self._lock:
                self._maintenance = False
                self._wake_waiters_locked()

    def _release_locked(self, lease: ImageMemoryLease) -> None:
        lease.active = False
        self._used -= lease.reserved_bytes
        if lease.reserved_bytes:
            _observe("image_memory_released", reserved_bytes=lease.reserved_bytes)
        self._wake_waiters_locked()

    def _wake_waiters_locked(self) -> None:
        for event, loop in self._waiters.items():
            if not loop.is_closed():
                loop.call_soon_threadsafe(event.set)


_current_source: ContextVar[tuple[ImageMemoryLease, tuple[str, str] | None] | None] = (
    ContextVar("image_memory_source", default=None)
)


@contextmanager
def bind_image_memory_lease(
    lease: ImageMemoryLease | None, source: tuple[str, str] | None = None
) -> Iterator[None]:
    """Keep prepared image ownership visible through context and post-turn work."""
    if lease is None:
        yield
        return
    if not lease.active:
        raise RuntimeError("Image memory reservation is closed")
    token = _current_lease.set(lease)
    source_token = _current_source.set((lease, source))
    try:
        yield
    finally:
        _current_source.reset(source_token)
        _current_lease.reset(token)


@asynccontextmanager
async def image_work_scope(
    original_bytes: int = 0, *, source: tuple[str, str] | None = None
) -> AsyncIterator[ImageMemoryLease | None]:
    """Own standalone image work or borrow its caller without waiting on itself."""
    from core.runtime.state import get_runtime_context, has_runtime_context

    if not has_runtime_context():
        if original_bytes:
            raise RuntimeError("Image work requires an active runtime")
        yield None
        return
    parent = _current_lease.get()
    if parent is not None and parent.active:
        owner = _current_source.get()
        if original_bytes:
            same_source = (
                owner is not None
                and owner[0] is parent
                and source is not None
                and owner[1] == source
            )
            parent.ensure(
                max(parent.original_bytes, original_bytes)
                if same_source
                else parent.original_bytes + original_bytes
            )
        yield parent
        return
    lease = await get_runtime_context().image_memory.acquire(original_bytes)
    try:
        with bind_image_memory_lease(lease, source):
            yield lease
    finally:
        lease.close()


@contextmanager
def synchronous_image_work(
    original_bytes: int = 0,
    *,
    decoded_bytes: int = 0,
    add_originals: bool = False,
    independent: bool = False,
) -> Iterator[ImageMemoryLease | None]:
    """Own synchronous worker lifetime or retain a live caller through local work."""
    from core.runtime.state import get_runtime_context, has_runtime_context

    parent = _current_lease.get()
    if parent is not None and not independent:
        with parent.hold():
            parent.ensure(
                original_bytes, decoded_bytes=decoded_bytes, add_originals=add_originals
            )
            yield parent
        return
    if not has_runtime_context():
        yield None
        return
    lease = get_runtime_context().image_memory.acquire_sync(
        original_bytes, decoded_bytes=decoded_bytes
    )
    try:
        with bind_image_memory_lease(lease):
            yield lease
    finally:
        lease.close()
