"""System maintenance creates online snapshots without accepting arbitrary paths."""

import sqlite3

import pytest

from validation.support.application import Application

pytestmark = pytest.mark.scenario


async def test_system_database_backups_preserve_live_wal_and_confine_paths(
    app: Application,
) -> None:
    app.vault("DatabaseBackups")
    await app.start()
    root = app.root / "system"
    with sqlite3.connect(root / "file_state.db") as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute("CREATE TABLE backup_probe(value TEXT)")
        source.execute("INSERT INTO backup_probe VALUES ('committed WAL content')")
        source.commit()
        (root / "unregistered.db").write_bytes(b"not an owned database")
        listed = app.request("/api/system/databases")
        assert listed.status_code == 200
        names = {item["name"] for item in listed.json()}
        assert "file_state" in names and "unregistered" not in names
        selected = app.request(
            "/api/system/databases/backup", "POST", {"database": "file_state"}
        )
        assert selected.status_code == 200 and selected.json()["success"]
        backup = root / selected.json()["backups"][0]["path"]
        assert backup.parent == root / "backups"
        with sqlite3.connect(backup) as snapshot:
            assert snapshot.execute("SELECT value FROM backup_probe").fetchall() == [
                ("committed WAL content",)
            ]
        assert backup.stat().st_mode & 0o077 == 0
        all_backups = app.request("/api/system/databases/backup", "POST", {})
        assert all_backups.status_code == 200 and all_backups.json()["success"]
        assert {item["database"] for item in all_backups.json()["backups"]} == names
        assert backup.exists()
        before = set((root / "backups").iterdir())
        rejected = app.request(
            "/api/system/databases/backup", "POST", {"database": "../unregistered"}
        )
        assert rejected.status_code == 400
        assert set((root / "backups").iterdir()) == before

    # A bad database must not abort the other backups or leave a partial snapshot.
    (root / "session_summaries.db").write_bytes(b"not a SQLite database")
    partial = app.request("/api/system/databases/backup", "POST", {})
    assert partial.status_code == 200 and not partial.json()["success"]
    outcomes = {item["database"]: item for item in partial.json()["backups"]}
    assert outcomes["session_summaries"]["error"]
    assert outcomes["file_state"]["path"]
    assert not list((root / "backups").glob("session_summaries-*.db"))
