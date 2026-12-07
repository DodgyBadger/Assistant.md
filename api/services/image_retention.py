"""Authorized preview, expiry and explicit physical database compaction."""

import shutil
import sqlite3
import time
from contextlib import closing, nullcontext
from pathlib import Path

from core.chat.image_retention import StaleImageTrimPreview, trim_images
from core.database import connect_sqlite_from_system_db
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
    sessions = {
        session.session_id
        for session in runtime.chat_session_access.list_sessions(request.vault_name)
    }
    tasks = await runtime.task_coordinator.list_tasks(include_terminal=False)
    active = {
        str(task.metadata.get("session_id"))
        for task in tasks
        if task.metadata.get("vault") == request.vault_name
    }
    try:
        with nullcontext() if request.dry_run else runtime.image_memory.maintenance():
            with closing(connect_sqlite_from_system_db("chat_sessions")) as conn:
                conn.execute("PRAGMA busy_timeout=1000")
                result = trim_images(
                    conn,
                    vault_name=request.vault_name,
                    authorized_sessions=sessions,
                    active_sessions=active,
                    older_than_days=request.older_than_days,
                    dry_run=request.dry_run,
                    preview_token=request.preview_token,
                )
    except (StaleImageTrimPreview, ImageMaintenanceBusy) as exc:
        raise APIException(409, "ImageTrimUnavailable", str(exc)) from exc
    except sqlite3.OperationalError as exc:
        raise APIException(
            409, "ImageTrimBusy", "Chat storage is busy; retry cleanup shortly."
        ) from exc
    logger.info(
        "Chat image cleanup previewed" if request.dry_run else "Chat images expired",
        data={
            "event": (
                "chat_image_trim_preview"
                if request.dry_run
                else "chat_image_trim_completed"
            ),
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
    if await runtime.task_coordinator.list_tasks(include_terminal=False):
        raise APIException(
            409,
            "ChatDatabaseBusy",
            "Wait for active work to finish before compacting chat storage.",
        )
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
            conn.execute("VACUUM")
            conn.set_progress_handler(None, 0)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if (
                conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or conn.execute("PRAGMA foreign_key_check").fetchall()
            ):
                raise RuntimeError(
                    "Chat database integrity check failed after compaction"
                )
    except (ImageMaintenanceBusy, sqlite3.OperationalError) as exc:
        raise APIException(
            409,
            "ChatDatabaseBusy",
            "Compaction could not finish; chat storage was retained. Retry when idle with sufficient free disk space.",
        ) from exc
    after = _database_bytes(path)
    logger.info(
        "Chat database compacted",
        data={
            "event": "chat_database_compacted",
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
