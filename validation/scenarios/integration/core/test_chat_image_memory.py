"""Image admission precedes hydration and leaves lightweight chats responsive."""

import asyncio
from pathlib import Path

import pytest

from validation.support.application import Application
from validation.support.chat.chat_retry_provider import retry_provider
from validation.support.chat.chat_tasks import chat_turn
from validation.support.chat.session_ops_chat import configure_provider
from validation.support.memory.image_storage_reads import image_blob_reads

pytestmark = pytest.mark.scenario


async def test_image_capacity_refuses_before_hydration_and_releases_waiters(
    app: Application,
) -> None:
    vault = app.vault("ImageMemoryAdmission")
    await app.start()
    from pydantic_ai import BinaryContent
    from pydantic_ai.messages import (
        ModelRequest,
        ModelResponse,
        TextPart,
        UserPromptPart,
    )

    from core.runtime.state import get_runtime_context

    image = BinaryContent.from_path(Path("validation/fixtures/files/test_image.jpg"))
    store = get_runtime_context().chat_store
    for session in ("oversized", "first", "waiting", "after", "after-cancel"):
        store.ensure_session(session, vault.name, owner_principal_id="local-user")
        store.add_messages(
            session,
            vault.name,
            [
                ModelRequest(
                    parts=[UserPromptPart(content=["Retained original.", image])]
                ),
                ModelResponse(parts=[TextPart(content="Reviewed.")]),
            ],
        )
    with retry_provider() as server:
        server.mode = "success"
        configure_provider(app, server)
        assert (
            app.request(
                "/api/system/models/session-ops-model",
                "PUT",
                {
                    "provider": "session-ops-provider",
                    "model_string": "session-ops-model",
                    "capabilities": ["text", "vision"],
                },
            ).status_code
            == 200
        )
        assert (
            app.request(
                "/api/system/settings/general/image_memory_budget_mb",
                "PUT",
                {"value": "16"},
            ).status_code
            == 200
        )
        with image_blob_reads() as reads:
            oversized = await chat_turn(
                app,
                {
                    "vault_name": vault.name,
                    "session_id": "oversized",
                    "model": "session-ops-model",
                    "prompt": "Continue.",
                },
            )
        assert oversized["task"]["status"] == "failed"
        assert not server.requests
        assert not reads, "Oversized history was hydrated before image admission"
        from pydantic_ai import DeferredToolRequests
        from pydantic_ai.messages import ToolCallPart

        from core.chat.deferred_reviews import create_deferred_review

        call = ToolCallPart(
            tool_name="file_write",
            tool_call_id="capacity-review",
            args={"operation": "write", "path": "Denied.md", "content": "Not written"},
        )
        review = create_deferred_review(
            vault_name=vault.name,
            session_id="capacity-review",
            originating_task_id="capacity-origin",
            requests=DeferredToolRequests(approvals=[call]),
            resume_messages=[
                ModelRequest(
                    parts=[UserPromptPart(content=["Review original.", image])]
                ),
                ModelResponse(parts=[call]),
            ],
            resume_config={"model": "session-ops-model", "tools": ["file_write"]},
        )
        with image_blob_reads() as reads:
            refused = await app.request_async(
                f"/api/vaults/{vault.name}/chat/capacity-review/deferred-reviews/{review.artifact_ref}/submit",
                "POST",
                {
                    "decisions": [
                        {"tool_call_id": "capacity-review", "decision": "deny"}
                    ]
                },
            )
            assert refused.status_code == 200, refused.text
            assert (await app.wait_task(refused.json()["task"]["task_id"]))[
                "status"
            ] == "failed"
        assert not reads, "Review resume loaded originals before capacity admission"
        assert not server.requests
        assert not (vault / "Denied.md").exists()
        assert (
            app.request(
                "/api/system/settings/general/compaction_strategy",
                "PUT",
                {"value": "recovery_card"},
            ).status_code
            == 200
        )
        with image_blob_reads() as reads:
            compacted = await app.request_async(
                "/api/chat/sessions/oversized/compact",
                "POST",
                {"vault_name": vault.name},
            )
        assert compacted.status_code == 413
        assert compacted.json()["error"] == "ImageMemoryCapacityExceeded"
        assert not reads, "Compaction loaded originals before capacity admission"
        assert (
            app.request(
                "/api/system/settings/general/image_memory_budget_mb",
                "PUT",
                {"value": "129"},
            ).status_code
            == 200
        )
        server.mode = "image_gate"
        first = await app.request_async(
            "/api/chat/tasks",
            "POST",
            {
                "vault_name": vault.name,
                "session_id": "first",
                "model": "session-ops-model",
                "prompt": "Continue.",
            },
        )
        assert first.status_code == 200
        first_id = first.json()["task"]["task_id"]
        assert await asyncio.to_thread(server.started.wait, 10)
        queued = await app.request_async(
            "/api/chat/tasks",
            "POST",
            {
                "vault_name": vault.name,
                "session_id": "waiting",
                "model": "session-ops-model",
                "prompt": "Continue.",
            },
        )
        assert queued.status_code == 200
        queued_id = queued.json()["task"]["task_id"]
        async with asyncio.timeout(10):
            while not app.events.contains(
                "image_memory_waiting", fields={"task_id": queued_id}
            ):
                await asyncio.sleep(0.01)
        light = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": "light",
                "model": "session-ops-model",
                "prompt": "Text only.",
            },
        )
        assert light["task"]["status"] == "completed"
        cancelled = await app.request_async(f"/api/tasks/{queued_id}/cancel", "POST")
        assert cancelled.status_code == 200
        assert (await app.wait_task(queued_id))["status"] == "cancelled"
        assert len(server.requests) == 2
        server.release.set()
        assert (await app.wait_task(first_id))["status"] == "completed"
        server.started.clear()
        server.release.clear()
        active = await app.request_async(
            "/api/chat/tasks",
            "POST",
            {
                "vault_name": vault.name,
                "session_id": "after",
                "model": "session-ops-model",
                "prompt": "Continue after release.",
            },
        )
        assert active.status_code == 200
        assert await asyncio.to_thread(server.started.wait, 10)
        active_id = active.json()["task"]["task_id"]
        assert (
            await app.request_async(f"/api/tasks/{active_id}/cancel", "POST")
        ).status_code == 200
        assert (await app.wait_task(active_id))["status"] == "cancelled"
        server.release.set()
        follow = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": "after-cancel",
                "model": "session-ops-model",
                "prompt": "Continue after release.",
            },
        )
        assert follow["task"]["status"] == "completed"
