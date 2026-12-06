"""Online snapshots of registered system databases into owned backup storage."""

import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from core.database import SYSTEM_DATABASES
from core.runtime.paths import get_system_root

from ..exceptions import APIException
from ..system_backup_models import (
    SystemDatabaseBackupInfo,
    SystemDatabaseBackupResponse,
    SystemDatabaseInfo,
)
from .shared import logger


def list_system_databases() -> list[SystemDatabaseInfo]:
    """List existing registered files, excluding symlinks and backup copies."""
    root = Path(get_system_root())
    return [
        SystemDatabaseInfo(name=name, description=definition.description)
        for name, definition in sorted(SYSTEM_DATABASES.items())
        if (root / f"{name}.db").is_file() and not (root / f"{name}.db").is_symlink()
    ]


def _snapshot(root: Path, database: str) -> str:
    source_path = root / f"{database}.db"
    if source_path.is_symlink() or not source_path.is_file():
        raise ValueError("Database is absent or is a symbolic link; refresh the list.")
    directory = root / "backups"
    if directory.is_symlink():
        raise ValueError("The system backups directory must not be a symbolic link.")
    directory.mkdir(mode=0o700, exist_ok=True)
    started = time.monotonic()

    def check_deadline(status: int, remaining: int, total: int) -> None:
        if time.monotonic() - started > 60:
            raise TimeoutError("Database backup exceeded 60 seconds; try again.")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    with NamedTemporaryFile(
        dir=directory, prefix=f"{database}-{stamp}-", suffix=".db", delete=False
    ) as reserved:
        destination = Path(reserved.name)
    try:
        with (
            closing(
                sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)
            ) as source,
            closing(sqlite3.connect(destination)) as target,
        ):
            source.backup(target, pages=256, progress=check_deadline)
    except (OSError, sqlite3.Error, TimeoutError):
        destination.unlink(missing_ok=True)
        raise
    return str(destination.relative_to(root))


def backup_system_databases(database: str | None) -> SystemDatabaseBackupResponse:
    """Snapshot one registered database or every available registered database."""
    available = {item.name for item in list_system_databases()}
    if database is not None:
        if database not in SYSTEM_DATABASES:
            raise APIException(
                400, "InvalidDatabase", "Select a registered system database."
            )
        if database not in available:
            raise APIException(
                404, "DatabaseNotFound", "Database is unavailable; refresh the list."
            )
        names = [database]
    else:
        names = sorted(available)
    root = Path(get_system_root()).resolve()
    results = []
    logger.info(
        "System database backup started",
        tag="database_backup",
        data={"databases": names},
    )
    for name in names:
        try:
            path = _snapshot(root, name)
        except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
            logger.error(
                "System database backup failed",
                tag="database_backup",
                data={"database": name, "error": str(exc)},
            )
            results.append(SystemDatabaseBackupInfo(database=name, error=str(exc)))
        else:
            logger.info(
                "System database backup completed",
                tag="database_backup",
                data={"database": name, "path": path},
            )
            results.append(SystemDatabaseBackupInfo(database=name, path=path))
    completed = sum(item.path is not None for item in results)
    return SystemDatabaseBackupResponse(
        success=completed == len(results),
        message=f"Saved {completed} of {len(results)} database backup(s) to system/backups.",
        backups=results,
    )
