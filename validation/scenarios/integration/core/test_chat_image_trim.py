"""Explicit age-based expiry preserves conversations and explains removed images."""

import asyncio
import sqlite3
from pathlib import Path
from threading import Event

import pytest

from validation.support.application import Application
from validation.support.memory.image_storage_reads import image_blob_reads

pytestmark = pytest.mark.scenario


async def test_chat_compaction_delays_task_admission_until_sqlite_finishes(
    app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.identity import SYSTEM_AUTHORITY
    from core.runtime.state import get_runtime_context

    await app.start()
    coordinator = get_runtime_context().task_coordinator
    vacuum_started = Event()
    release_vacuum = Event()
    connect = sqlite3.connect

    def pause_vacuum(statement: str) -> None:
        if statement == "VACUUM":
            vacuum_started.set()
            release_vacuum.wait(10)

    def observe_sqlite(database, *args, **kwargs):
        connection = connect(database, *args, **kwargs)
        if Path(database) == app.root / "system/chat_sessions.db":
            connection.set_trace_callback(pause_vacuum)
        return connection

    # Pause the real SQLite operation without replacing database or task outcomes.
    monkeypatch.setattr(sqlite3, "connect", observe_sqlite)
    compaction = asyncio.create_task(
        app.request_async("/api/chat/images/compact", "POST", {})
    )
    admission = None
    try:
        assert await asyncio.to_thread(vacuum_started.wait, 6)
        duplicate = await asyncio.wait_for(
            app.request_async("/api/chat/images/compact", "POST", {}), timeout=2
        )
        assert duplicate.status_code == 409, duplicate.text
        compaction.cancel()
        admission = asyncio.create_task(
            coordinator.create_queued_task(
                kind="workflow",
                scope="system",
                source="system",
                label="Text-only system work",
                authority=SYSTEM_AUTHORITY,
            )
        )
        completed, _ = await asyncio.wait({admission}, timeout=0.1)
        assert not completed, "Task admitted while SQLite was still compacting"
        assert not await asyncio.wait_for(
            coordinator.list_tasks(include_terminal=False), timeout=1
        )
    finally:
        release_vacuum.set()
        await asyncio.gather(compaction, return_exceptions=True)
        if admission is not None:
            task = await asyncio.wait_for(admission, timeout=6)
            await coordinator.mark_completed(task.task_id)


async def test_image_trim_preserves_history_shared_owners_and_reclaims_disk(
    app: Application,
) -> None:
    vault = app.vault("ImageTrimming")
    await app.start()
    from pydantic import TypeAdapter
    from pydantic_ai import BinaryContent, DeferredToolRequests, DeferredToolResults
    from pydantic_ai.messages import (
        ModelMessage,
        ModelRequest,
        ModelResponse,
        SystemPromptPart,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )

    from core.chat.deferred_reviews import (
        create_deferred_review,
        get_deferred_review,
        mark_deferred_review_submitted,
        mark_deferred_review_terminal,
    )
    from core.chat.image_storage import image_slots
    from core.chat.tool_history import analyze_tool_history
    from core.identity import SYSTEM_AUTHORITY
    from core.runtime.state import get_runtime_context

    runtime = get_runtime_context()
    store = runtime.chat_store
    original = Path("validation/fixtures/files/test_image.jpg").read_bytes()
    # Distinct bounded synthetic originals occupy reusable SQLite pages; no OOM test.
    old = BinaryContent(
        data=original + b"\0" * (2 * 1024 * 1024), media_type="image/jpeg"
    )
    reused = BinaryContent(data=original + b"reused", media_type="image/jpeg")
    protected = BinaryContent(data=original + b"pending", media_type="image/jpeg")
    literal_notice = "The file contains the literal text [IMAGE REMOVED]."
    for session, image in (("old", old), ("reuse-old", reused), ("pending", protected)):
        store.ensure_session(session, vault.name, owner_principal_id="local-user")
        store.add_messages(
            session,
            vault.name,
            [
                ModelRequest(
                    parts=[
                        UserPromptPart(content=["Keep this surrounding text.", image])
                    ]
                ),
                ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="file_read",
                            args={"path": "original.jpg"},
                            tool_call_id="read-original",
                        ),
                        ToolCallPart(
                            tool_name="file_read",
                            args={"path": "notes.md"},
                            tool_call_id="read-text",
                        ),
                    ]
                ),
                ModelRequest(
                    parts=[
                        ToolReturnPart(
                            tool_name="file_read",
                            tool_call_id="read-original",
                            content=(
                                ["File outcome.", image, old]
                                if session == "reuse-old"
                                else ["File outcome.", image]
                            ),
                        ),
                        ToolReturnPart(
                            tool_name="file_read",
                            tool_call_id="read-text",
                            content=literal_notice,
                        ),
                    ]
                ),
                ModelResponse(parts=[TextPart(content="Reviewed.")]),
            ],
        )
    for session in ("old", "reuse-old", "pending"):
        store.add_tool_event(
            session_id=session,
            vault_name=vault.name,
            tool_call_id="read-original",
            tool_name="file_read",
            event_type="call",
            args={"path": "original.jpg"},
        )
        store.add_tool_event(
            session_id=session,
            vault_name=vault.name,
            tool_call_id="read-original",
            tool_name="file_read",
            event_type="result",
            result_text="File outcome.",
            result_metadata={"status": "completed"},
        )
    for event_type in ("call", "result"):
        store.add_tool_event(
            session_id="old",
            vault_name=vault.name,
            tool_call_id="read-text",
            tool_name="file_read",
            event_type=event_type,
            args={"path": "notes.md"} if event_type == "call" else None,
            result_text=literal_notice if event_type == "result" else None,
            result_metadata={"status": "completed"} if event_type == "result" else None,
        )
    store.ensure_session("reused-call-id", vault.name, owner_principal_id="local-user")
    for content in (["Photo result", old], "Plain text result"):
        store.add_messages(
            "reused-call-id",
            vault.name,
            [
                ModelResponse(parts=[ToolCallPart("file_read", {}, "reused-id")]),
                ModelRequest(parts=[ToolReturnPart("file_read", content, "reused-id")]),
            ],
        )
    # Forks can preserve canonical calls while omitting ambiguous event rows.
    # Keep one persisted pair, for the later text result only.
    for event_type in ("call", "result"):
        store.add_tool_event(
            session_id="reused-call-id",
            vault_name=vault.name,
            tool_call_id="reused-id",
            tool_name="file_read",
            event_type=event_type,
            result_text="Plain text result" if event_type == "result" else None,
        )
    with store.transaction() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("UPDATE chat_messages SET created_at='2000-01-01 00:00:00'")
    summary = ModelRequest(parts=[SystemPromptPart(content="Retained context.")])
    store.add_context_checkpoint(
        session_id="old",
        vault_name=vault.name,
        checkpoint_id="trim-checkpoint",
        checkpoint_kind="recovery_card",
        source="validation",
        message_count_before=4,
        last_message_sequence_index=3,
        summary_message=summary,
        replacement_history=[summary, *store.get_history("old", vault.name)],
        replacement_source_sequence_indexes=[None, 0, 1, 2, 3],
    )
    store.fork_session(
        source_session_id="old",
        new_session_id="fork",
        vault_name=vault.name,
        through_sequence_index=3,
        title="Shared original",
    )
    store.ensure_session("new", vault.name, owner_principal_id="local-user")
    store.add_messages(
        "new",
        vault.name,
        [ModelRequest(parts=[UserPromptPart(content=["A new attachment.", reused])])],
    )
    reviews = []
    for session in ("old", "pending"):
        reviews.append(
            create_deferred_review(
                vault_name=vault.name,
                session_id=session,
                originating_task_id="trim-fixture",
                requests=DeferredToolRequests(
                    calls=[
                        ToolCallPart(tool_name="probe", args={}, tool_call_id="probe")
                    ]
                ),
                resume_messages=store.get_history(session, vault.name),
                resume_config={},
            )
        )
    mark_deferred_review_submitted(
        vault_name=vault.name,
        session_id="old",
        artifact_ref=reviews[0].artifact_ref,
        results=DeferredToolResults(calls={"probe": "done"}),
        resumed_task_id="trim-completed-review",
    )
    mark_deferred_review_terminal(
        vault_name=vault.name,
        session_id="old",
        artifact_ref=reviews[0].artifact_ref,
        status="completed",
    )
    # Model a legacy canonical row retained in a newer, BLOB-backed checkpoint.
    inline = BinaryContent(data=original + b"legacy", media_type="image/jpeg")
    legacy_message = ModelRequest(parts=[UserPromptPart(content=["Legacy", inline])])
    store.ensure_session("legacy", vault.name, owner_principal_id="local-user")
    store.add_messages("legacy", vault.name, [legacy_message])
    with store.transaction() as conn:
        conn.execute(
            "UPDATE chat_messages SET message_json=? WHERE vault_name=? AND session_id='legacy'",
            (TypeAdapter(ModelMessage).dump_json(legacy_message).decode(), vault.name),
        )
        conn.execute(
            "DELETE FROM chat_image_owners WHERE vault_name=? AND session_id='legacy'",
            (vault.name,),
        )
    store.add_context_checkpoint(
        session_id="legacy",
        vault_name=vault.name,
        checkpoint_id="legacy-checkpoint",
        checkpoint_kind="recovery_card",
        source="validation",
        message_count_before=1,
        last_message_sequence_index=0,
        summary_message=summary,
        replacement_history=[summary, legacy_message],
        replacement_source_sequence_indexes=[None, 0],
    )
    with store.transaction() as conn:
        conn.execute(
            "UPDATE chat_compaction_checkpoints SET created_at='2000-01-01 00:00:00' "
            "WHERE vault_name=? AND checkpoint_id='legacy-checkpoint'",
            (vault.name,),
        )
    backup = app.request(
        "/api/system/databases/backup", "POST", {"database": "chat_sessions"}
    )
    assert backup.status_code == 200 and backup.json()["success"]
    backup_path = app.root / "system" / backup.json()["backups"][0]["path"]
    request = {"vault_name": vault.name, "older_than_days": 30}
    with image_blob_reads() as reads:
        preview = await app.request_async("/api/chat/images/trim", "POST", request)
    assert preview.status_code == 200, preview.text
    estimate = preview.json()
    assert estimate["eligible_originals"] == 1 and estimate["reclaimable_bytes"] == len(
        old.data
    )
    assert estimate["protected_originals"] == 3 and not reads
    # A new owner invalidates the exact preview even when it copies old timestamps.
    store.fork_session(
        source_session_id="old",
        new_session_id="another-fork",
        vault_name=vault.name,
        through_sequence_index=3,
        title="Later owner",
    )
    stale = await app.request_async(
        "/api/chat/images/trim",
        "POST",
        {**request, "dry_run": False, "preview_token": estimate["preview_token"]},
    )
    assert stale.status_code == 409
    estimate = (
        await app.request_async("/api/chat/images/trim", "POST", request)
    ).json()
    with image_blob_reads() as reads:
        trimmed = await app.request_async(
            "/api/chat/images/trim",
            "POST",
            {**request, "dry_run": False, "preview_token": estimate["preview_token"]},
        )
    assert trimmed.status_code == 200, trimmed.text
    assert trimmed.json()["removed_bytes"] == len(old.data) and not reads
    retained_legacy = store.get_history("legacy", vault.name)[-1]
    assert [image.data for _, _, image in image_slots(retained_legacy)] == [inline.data]
    for session in ("old", "fork", "another-fork"):
        history = store.get_history(session, vault.name)
        assert store.get_session(session, vault.name) is not None
        assert analyze_tool_history(history).ok
        rendered = " ".join(
            str(part.content)
            for message in history
            for part in message.parts
            if hasattr(part, "content")
        )
        assert "Keep this surrounding text." in rendered and "File outcome." in rendered
        assert "[IMAGE REMOVED]" in rendered
        assert all(
            row.image_bytes == 0
            for row in store.get_stored_messages(
                session, vault.name, metadata_only=True
            )
        )
        detail = app.request(
            f"/api/chat/sessions/{session}", params={"vault_name": vault.name}
        )
        assert detail.status_code == 200 and "[IMAGE REMOVED]" in detail.text
        tool = app.request(
            f"/api/chat/sessions/{session}/tools/read-original",
            params={"vault_name": vault.name},
        )
        assert tool.status_code == 200, tool.text
        assert tool.json()["result_metadata"]["image_availability"] == "removed"
        assert "[IMAGE REMOVED]" in tool.json()["result_text"]

    unrelated_tool = app.request(
        "/api/chat/sessions/old/tools/read-text", params={"vault_name": vault.name}
    ).json()
    assert unrelated_tool["result_text"] == literal_notice
    assert "image_availability" not in unrelated_tool["result_metadata"]
    assert [
        event.result_text
        for event in store.get_tool_events("reused-call-id", vault.name)
        if event.event_type == "result"
    ] == ["Plain text result"]
    assert "[IMAGE REMOVED]" in str(
        store.get_history("reused-call-id", vault.name)[1].parts[0].content
    )

    mixed_tool = app.request(
        "/api/chat/sessions/reuse-old/tools/read-original",
        params={"vault_name": vault.name},
    ).json()
    assert mixed_tool["result_metadata"]["image_availability"] == "partially_removed"
    mixed_content = store.get_history("reuse-old", vault.name)[2].parts[0].content
    assert mixed_content[1].data == reused.data
    assert "[IMAGE REMOVED]" in mixed_content[2]

    completed = get_deferred_review(
        vault_name=vault.name, session_id="old", artifact_ref=reviews[0].artifact_ref
    )
    assert "[IMAGE REMOVED]" in str(completed.resume_messages[1].parts[0].content)
    assert (
        store.get_history("new", vault.name)[0].parts[0].content[1].data == reused.data
    )
    assert (
        get_deferred_review(
            vault_name=vault.name,
            session_id="pending",
            artifact_ref=reviews[1].artifact_ref,
        )
        .resume_messages[0]
        .parts[0]
        .content[1]
        .data
        == protected.data
    )
    import json

    from validation.support.authoring.delegate_image_delivery import image_payloads
    from validation.support.chat.chat_retry_provider import retry_provider
    from validation.support.chat.chat_tasks import chat_turn
    from validation.support.chat.session_ops_chat import configure_provider

    with retry_provider() as provider:
        provider.mode = "success"
        configure_provider(app, provider)
        continued = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": "old",
                "model": "session-ops-model",
                "prompt": "Continue from the retained conversation.",
            },
        )
        assert continued["task"]["status"] == "completed"
        assert "[IMAGE REMOVED]" in json.dumps(provider.requests)
        assert not list(image_payloads(provider.requests))
    maintenance_task = await runtime.task_coordinator.create_queued_task(
        kind="workflow",
        scope="system",
        source="system",
        label="Queued system work",
        authority=SYSTEM_AUTHORITY,
    )
    try:
        busy = await app.request_async("/api/chat/images/compact", "POST", {})
        assert busy.status_code == 409, busy.text
    finally:
        await runtime.task_coordinator.mark_completed(maintenance_task.task_id)
    compact = await app.request_async("/api/chat/images/compact", "POST", {})
    assert compact.status_code == 200, compact.text
    assert compact.json()["after_bytes"] < compact.json()["before_bytes"]
    with sqlite3.connect(app.root / "system/chat_sessions.db") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    with sqlite3.connect(app.root / "system/chat_sessions.db") as writer:
        writer.execute("BEGIN IMMEDIATE")
        busy = await app.request_async("/api/chat/images/compact", "POST", {})
        assert busy.status_code == 409
        writer.rollback()
    assert "[IMAGE REMOVED]" in str(
        store.get_history("fork", vault.name)[1].parts[0].content
    )
    # Re-uploading identical bytes creates a fresh attachment, never resurrection.
    store.add_messages(
        "old",
        vault.name,
        [ModelRequest(parts=[UserPromptPart(content=["Uploaded again.", old])])],
    )
    assert store.get_history("old", vault.name)[-1].parts[0].content[1].data == old.data
    assert "[IMAGE REMOVED]" in str(
        store.get_history("fork", vault.name)[1].parts[0].content
    )
    with sqlite3.connect(backup_path) as conn:
        assert conn.execute("SELECT count(*) FROM chat_image_blobs").fetchone()[0] == 4
    assert backup_path.exists()

    purged = await app.request_async(
        "/api/chat/sessions/purge",
        "POST",
        {"vault_name": vault.name, "older_than_days": None},
    )
    assert purged.status_code == 200 and purged.json()["deleted"] > 0
    with sqlite3.connect(app.root / "system/chat_sessions.db") as conn:
        assert conn.execute("SELECT count(*) FROM chat_image_blobs").fetchone()[0] == 0
    assert backup_path.exists()
