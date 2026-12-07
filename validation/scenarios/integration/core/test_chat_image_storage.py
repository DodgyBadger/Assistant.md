"""Original chat images remain owned across checkpoints, forks, reviews and backups."""

import base64
import sqlite3
from pathlib import Path

import pytest

from validation.support.application import Application
from validation.support.memory.image_storage_reads import image_blob_reads

pytestmark = pytest.mark.scenario


async def test_image_ownership_survives_fork_review_and_backup(
    app: Application,
) -> None:
    vault = app.vault("ChatImageStorage")
    await app.start()
    from pydantic import TypeAdapter
    from pydantic_ai import BinaryContent, DeferredToolRequests
    from pydantic_ai.messages import (
        ModelMessage,
        ModelRequest,
        ModelResponse,
        SystemPromptPart,
        TextPart,
        ToolCallPart,
        UserPromptPart,
    )

    from core.chat.chat_store import ChatHistoryCorruptionError, ChatStore
    from core.chat.deferred_reviews import create_deferred_review, get_deferred_review
    from core.runtime.state import get_runtime_context

    store = get_runtime_context().chat_store
    source = "image-owner-source"
    child = "image-owner-child"
    store.ensure_session(source, vault.name, owner_principal_id="local-user")
    image_path = vault / "original.jpg"
    original = Path("validation/fixtures/files/test_image.jpg").read_bytes()
    image_path.write_bytes(original)
    image = BinaryContent.from_path(image_path)
    legacy = ModelRequest(
        parts=[UserPromptPart(content=["Legacy inline request.", image])]
    )
    messages = [
        legacy,
        ModelResponse(parts=[TextPart(content="Legacy answer.")]),
        ModelRequest(parts=[UserPromptPart(content=["Keep original.", image, image])]),
        ModelResponse(parts=[TextPart(content="Original reviewed.")]),
    ]
    store.add_messages(source, vault.name, messages)
    # Install one real old-format row; no backfill or whole-session conversion.
    with store.transaction() as conn:
        conn.execute(
            "UPDATE chat_messages SET message_json=? WHERE session_id=? AND sequence_index=0",
            (TypeAdapter(ModelMessage).dump_json(legacy).decode(), source),
        )
        conn.execute(
            "DELETE FROM chat_image_owners WHERE session_id=? AND owner_kind='message' AND owner_key='0'",
            (source,),
        )
        persisted = conn.execute(
            "SELECT message_json FROM chat_messages WHERE session_id=? AND sequence_index=2",
            (source,),
        ).fetchone()[0]
    assert base64.urlsafe_b64encode(original).decode() not in persisted
    assert base64.b64encode(original).decode() not in persisted
    assert len(persisted) < len(original)
    image_path.unlink()
    from core.memory.session_map.evidence import resolve_session_map_evidence_range

    with image_blob_reads() as evidence_reads:
        evidence = resolve_session_map_evidence_range(
            store=store,
            session_id=source,
            vault_name=vault.name,
            source_start_sequence_index=2,
            source_end_sequence_index=3,
            history_revision=store.get_session_history_revision(source, vault.name),
        )
    assert evidence.status == "resolved" and evidence.evidence[0].source_digest
    assert not evidence_reads, "Text evidence hydration read image originals"
    summary = ModelRequest(parts=[SystemPromptPart(content="Retained image context.")])
    store.add_context_checkpoint(
        session_id=source,
        vault_name=vault.name,
        checkpoint_id="image-owner-checkpoint",
        checkpoint_kind="recovery_card",
        source="validation",
        message_count_before=4,
        last_message_sequence_index=3,
        summary_message=summary,
        replacement_history=[summary, *messages[2:]],
        replacement_source_sequence_indexes=None,
    )
    assert [
        row.fork_sequence_index for row in store.get_stored_messages(source, vault.name)
    ] == [None, 2, 3]
    with image_blob_reads() as fork_reads:
        store.fork_session(
            source_session_id=source,
            new_session_id=child,
            vault_name=vault.name,
            through_sequence_index=3,
            title="Image fork",
        )
    assert (
        not fork_reads
    ), "Fork should copy stored image ownership without reading original bytes"
    review = create_deferred_review(
        vault_name=vault.name,
        session_id=child,
        originating_task_id="storage-probe",
        requests=DeferredToolRequests(
            calls=[
                ToolCallPart(tool_name="probe", args={}, tool_call_id="review-probe")
            ]
        ),
        resume_messages=store.get_history(child, vault.name),
        resume_config={},
    )
    from core.utils.history_tokens import estimate_history_tokens

    with image_blob_reads() as native_reads:
        expected_tokens = estimate_history_tokens(store.get_history(child, vault.name))
    assert native_reads, "The observer must detect actual native hydration"
    with image_blob_reads() as view_reads:
        assert store.get_message_count(child, vault.name) == 3
        review_detail = app.request(
            f"/api/vaults/{vault.name}/chat/{child}/deferred-reviews/{review.artifact_ref}"
        )
        assert review_detail.status_code == 200
        detail = app.request(
            f"/api/chat/sessions/{child}", params={"vault_name": vault.name}
        )
        status = app.request(
            f"/api/chat/sessions/{child}/compaction-status",
            params={"vault_name": vault.name},
        )
    assert detail.status_code == 200 and detail.json()["pending_review"]
    assert (
        status.status_code == 200
        and status.json()["estimated_tokens_before"] == expected_tokens
    )
    assert not view_reads, "History display and status read original image BLOBs"
    store.delete_sessions(vault.name, session_id=source)
    assert store.get_history(child, vault.name)[1].parts[0].content[1].data == original
    assert (
        store.get_history(child, vault.name, mode="raw")[0].parts[0].content[1].data
        == original
    )
    db = app.root / "system/chat_sessions.db"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM chat_image_blobs").fetchone()[0] == 1
    saved = app.request(
        "/api/system/databases/backup", "POST", {"database": "chat_sessions"}
    )
    assert saved.status_code == 200 and saved.json()["success"]
    restore = app.root / "restored-system"
    restore.mkdir()
    (restore / "chat_sessions.db").write_bytes(
        (app.root / "system" / saved.json()["backups"][0]["path"]).read_bytes()
    )
    restored = ChatStore(str(restore))
    assert (
        restored.get_history(child, vault.name)[1].parts[0].content[2].data == original
    )
    # The blob exists, but an unrelated owner cannot resolve it.
    with restored.transaction() as conn:
        conn.execute(
            "DELETE FROM chat_image_owners WHERE session_id=? AND owner_kind='message' AND owner_key='2'",
            (child,),
        )
    with pytest.raises(ChatHistoryCorruptionError):
        restored.get_history(child, vault.name, mode="raw")
    aborted = ModelRequest(
        parts=[
            UserPromptPart(
                content=[
                    BinaryContent(
                        data=original + b"rollback-probe", media_type="image/jpeg"
                    )
                ]
            )
        ]
    )
    with pytest.raises(RuntimeError, match="rollback probe"):
        with store.transaction() as conn:
            store.add_messages(child, vault.name, [aborted], connection=conn)
            raise RuntimeError("rollback probe")
    assert store.get_message_count(child, vault.name, mode="raw") == 4
    store.replace_session_messages(child, vault.name, [])
    retained_review = get_deferred_review(
        vault_name=vault.name, session_id=child, artifact_ref=review.artifact_ref
    )
    assert retained_review.resume_messages[1].parts[0].content[1].data == original
    with sqlite3.connect(db) as conn:
        raw_review = conn.execute(
            "SELECT resume_messages_json FROM chat_deferred_reviews WHERE artifact_ref=?",
            (review.artifact_ref,),
        ).fetchone()[0]
        assert base64.urlsafe_b64encode(original).decode() not in raw_review
        assert conn.execute("SELECT count(*) FROM chat_image_blobs").fetchone()[0] == 1
    store.delete_sessions(vault.name, session_id=child)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM chat_image_blobs").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
