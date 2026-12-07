"""Request-owned image staging transferred to accepted chat tasks."""

from __future__ import annotations

from dataclasses import dataclass, field
from tempfile import TemporaryFile
from typing import BinaryIO
from uuid import uuid4

from pydantic_ai import BinaryContent

from core.logger import UnifiedLogger
from core.runtime.image_memory import ImageMemoryLease
from core.runtime.paths import get_system_root
from core.utils.image_validation import estimate_image_decode_bytes

logger = UnifiedLogger(tag="chat-image-upload")


def _observe(event: str, upload: UploadedImageAttachment) -> None:
    from core.runtime.execution_tasks import get_current_execution_task

    task = get_current_execution_task()
    logger.set_sinks(["validation"]).info(
        event,
        data={
            "event": event,
            "staging_id": upload.staging_id,
            "size_bytes": upload.size_bytes,
            "task_id": task.task_id if task else None,
        },
    )


@dataclass
class UploadedImageAttachment:
    """An anonymous file handle; queued state never contains native image bytes."""

    display_name: str
    media_type: str
    _file: BinaryIO = field(repr=False)
    size_bytes: int = field(default=0, init=False)
    decoded_bytes: int = field(default=0, init=False)
    staging_id: str = field(default_factory=lambda: uuid4().hex, init=False)
    _sealed: bool = field(default=False, init=False, repr=False)

    @classmethod
    def create(cls, *, display_name: str, media_type: str) -> UploadedImageAttachment:
        directory = get_system_root() / "staging" / "chat-images"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        upload = cls(
            display_name=display_name,
            media_type=media_type,
            _file=TemporaryFile(mode="w+b", dir=directory),
        )
        _observe("chat_image_stage_created", upload)
        return upload

    def append(self, chunk: bytes) -> None:
        if self._sealed:
            raise RuntimeError("An uploaded image cannot change after staging")
        written = self._file.write(chunk)
        if written != len(chunk):
            raise OSError("Uploaded image could not be completely staged")
        self.size_bytes += written

    def seal(self) -> None:
        self._file.flush()
        self._file.seek(0)
        self.decoded_bytes = estimate_image_decode_bytes(self._file)
        self._sealed = True
        _observe("chat_image_staged", self)

    def load_content(self, lease: ImageMemoryLease) -> BinaryContent:
        if not self._sealed or not lease.active:
            raise RuntimeError(
                "Uploaded images require staging and a live image reservation"
            )
        lease.ensure(
            max(lease.original_bytes, self.size_bytes), decoded_bytes=self.decoded_bytes
        )
        self._file.seek(0)
        data = self._file.read(self.size_bytes + 1)
        if len(data) != self.size_bytes:
            raise ValueError("Uploaded image changed after staging; upload it again")
        _observe("chat_image_loaded", self)
        return BinaryContent(data=data, media_type=self.media_type)

    def close(self) -> None:
        if self._file.closed:
            return
        self._file.close()
        _observe("chat_image_stage_released", self)


def close_image_uploads(uploads: list[UploadedImageAttachment] | None) -> None:
    """Release all owned handles, including when one close reports an error."""
    errors: list[Exception] = []
    for upload in uploads or ():
        try:
            upload.close()
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise ExceptionGroup("Uploaded image cleanup failed", errors)
