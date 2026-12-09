"""Authorized preview, expiry and explicit physical database compaction."""

import asyncio
import shutil
import sqlite3
import time
from contextlib import closing, nullcontext
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from core.chat.image_retention import StaleImageTrimPreview, trim_images
from core.database import connect_sqlite_from_system_db
from core.identity import require_current_execution_authority
from core.runtime.execution_tasks import ExecutionMaintenanceBusy
from core.runtime.image_memory import ImageMaintenanceBusy
from core.runtime.paths import get_system_root
from core.runtime.state import get_runtime_context

from ..exceptions import APIException
from ..image_trim_models import (
    ImageDatabaseCompactResponse,
    ImageTrimRequest,
    ImageTrimResponse,
)
from .shared import logger
from .vault_files import resolve_vault_root


async def trim_chat_images(request: ImageTrimRequest) -> ImageTrimResponse:
    resolve_vault_root(request.vault_name)
    runtime = get_runtime_context()
    principal_id = require_current_execution_authority().principal_id
    tasks = await runtime.execution_task_access.list_tasks(include_terminal=False)
    active = {
        str(task.metadata.get("session_id"))
        for task in tasks
        if task.metadata.get("vault") == request.vault_name
    }
    return await run_in_threadpool(_trim_chat_images, request, principal_id, active)


def _trim_chat_images(
    request: ImageTrimRequest, principal_id: str, active: set[str]
) -> ImageTrimResponse:
    runtime = get_runtime_context()
    try:
        with nullcontext() if request.dry_run else runtime.image_memory.maintenance():
            with closing(connect_sqlite_from_system_db("chat_sessions")) as conn:
                conn.execute("PRAGMA busy_timeout=1000")
                result = trim_images(
                    conn,
                    vault_name=request.vault_name,
                    principal_id=principal_id,
                    active_sessions=active,
                    older_than_days=request.older_than_days,
                    dry_run=request.dry_run,
                    preview_token=request.preview_token,
                )
    except (StaleImageTrimPreview, ImageMaintenanceBusy) as exc:
        _log_maintenance_refusal("chat_image_trim_refused", type(exc).__name__)
        raise APIException(409, "ImageTrimUnavailable", str(exc)) from exc
    except sqlite3.OperationalError as exc:
        if _primary_sqlite_code(exc) not in _SQLITE_CONTENTION:
            raise
        _log_maintenance_refusal("chat_image_trim_refused", "database_busy")
        raise APIException(
            409, "ImageTrimBusy", "Chat storage is busy. Retry cleanup shortly."
        ) from exc
    logger.info(
        "Chat image cleanup previewed" if request.dry_run else "Chat images expired",
        data={
            "event": (
                "chat_image_trim_preview"
                if request.dry_run
                else "chat_image_trim_completed"
            ),
            "status": "completed",
            "vault_name": request.vault_name,
            **{key: value for key, value in result.items() if key != "preview_token"},
        },
    )
    message = (
        f"{result['eligible_originals']} original(s), {result['reclaimable_bytes']} bytes can be removed from {result['affected_sessions']} session(s); {result['protected_originals']} shared/recent/protected original(s) retained."
        if request.dry_run
        else f"Removed {result['removed_originals']} original(s), releasing {result['removed_bytes']} bytes for database reuse. Chats and text were kept. Compact the database to reclaim disk space; existing backups are unchanged."
    )
    return ImageTrimResponse(**result, message=message)


_SQLITE_CONTENTION = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def _primary_sqlite_code(exc: sqlite3.OperationalError) -> int:
    return getattr(exc, "sqlite_errorcode", 0) & 0xFF


def _log_maintenance_refusal(event: str, reason: str) -> None:
    logger.info(
        "Chat storage maintenance refused",
        data={"event": event, "status": "refused", "reason": reason},
    )


def _database_bytes(path: Path) -> int:
    """Include committed WAL content when reporting disk space reclaimed."""
    total = 0
    for candidate in (path, Path(str(path) + "-wal")):
        try:
            total += candidate.stat().st_size
        except FileNotFoundError:
            continue
    return total


async def compact_chat_image_database() -> ImageDatabaseCompactResponse:
    runtime = get_runtime_context()

    async def compact_when_idle() -> ImageDatabaseCompactResponse:
        try:
            async with runtime.task_coordinator.exclusive_maintenance():
                return await run_in_threadpool(_compact_chat_image_database)
        except ExecutionMaintenanceBusy:
            _log_maintenance_refusal("chat_database_compaction_refused", "active_work")
            raise APIException(
                409,
                "ChatDatabaseBusy",
                "Wait for active work to finish before compacting chat storage.",
            ) from None

    # SQLite continues in the worker if the HTTP caller stops waiting.
    operation = asyncio.create_task(compact_when_idle())
    operation.add_done_callback(_observe_compaction_result)
    return await asyncio.shield(operation)


def _observe_compaction_result(
    operation: asyncio.Task[ImageDatabaseCompactResponse],
) -> None:
    if not operation.cancelled():
        operation.exception()


def _compact_chat_image_database() -> ImageDatabaseCompactResponse:
    runtime = get_runtime_context()
    path = Path(get_system_root()) / "chat_sessions.db"
    before = _database_bytes(path)
    started = time.monotonic()
    try:
        with (
            runtime.image_memory.maintenance(),
            closing(connect_sqlite_from_system_db("chat_sessions")) as conn,
        ):
            conn.execute("PRAGMA busy_timeout=1000")
            logical_bytes = (
                conn.execute("PRAGMA page_count").fetchone()[0]
                * conn.execute("PRAGMA page_size").fetchone()[0]
            )
            if shutil.disk_usage(path.parent).free < logical_bytes * 2:
                raise APIException(
                    409,
                    "ChatDatabaseSpaceRequired",
                    "Database compaction needs free temporary space of up to twice the database size.",
                )
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ImageMaintenanceBusy(
                    "Chat storage has active readers; retry compaction shortly."
                )
            conn.set_progress_handler(
                lambda: int(time.monotonic() - started > 60), 10000
            )
            logger.info(
                "Chat database compaction started",
                data={"event": "chat_database_compaction_started", "status": "started"},
            )
            conn.execute("VACUUM")
            if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ImageMaintenanceBusy(
                    "The database was compacted, but active readers prevented WAL truncation."
                )
            if (
                conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or conn.execute("PRAGMA foreign_key_check").fetchall()
            ):
                raise RuntimeError(
                    "Chat database integrity check failed after compaction"
                )
    except ImageMaintenanceBusy as exc:
        _log_maintenance_refusal("chat_database_compaction_refused", "database_busy")
        raise APIException(409, "ChatDatabaseBusy", str(exc)) from exc
    except sqlite3.OperationalError as exc:
        code = _primary_sqlite_code(exc)
        if code in _SQLITE_CONTENTION:
            error = "ChatDatabaseBusy"
            message = "Chat storage is busy. Retry compaction when it is idle."
        elif code == sqlite3.SQLITE_FULL:
            error = "ChatDatabaseSpaceRequired"
            message = "SQLite ran out of temporary disk space. Free space and retry compaction."
        elif code == sqlite3.SQLITE_INTERRUPT:
            error = "ChatDatabaseCompactionTimedOut"
            message = "SQLite maintenance exceeded its time limit."
        else:
            raise
        _log_maintenance_refusal("chat_database_compaction_refused", error)
        raise APIException(409, error, message) from exc
    after = _database_bytes(path)
    logger.info(
        "Chat database compacted",
        data={
            "event": "chat_database_compacted",
            "status": "completed",
            "before_bytes": before,
            "after_bytes": after,
        },
    )
    return ImageDatabaseCompactResponse(
        before_bytes=before,
        after_bytes=after,
        reclaimed_bytes=max(0, before - after),
        message=f"Chat database compacted; reclaimed {max(0,before-after)} bytes. Backups are unchanged.",
    )
