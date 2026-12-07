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
                {"value": "132"},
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
        from validation.support.chat.chat_surface_journeys import multipart_image_upload

        maintenance = {"vault_name": vault.name, "older_than_days": None}
        preview = await app.request_async("/api/chat/images/trim", "POST", maintenance)
        assert preview.status_code == 200
        busy = await app.request_async(
            "/api/chat/images/trim",
            "POST",
            {
                **maintenance,
                "dry_run": False,
                "preview_token": preview.json()["preview_token"],
            },
        )
        assert busy.status_code == 409, "Cleanup raced active image work"
        staged_checkpoint = app.events.checkpoint()
        queued = await asyncio.to_thread(
            multipart_image_upload, app, vault.name, "uploaded-waiting", image.data
        )
        assert queued.status_code == 200
        queued_id = queued.json()["task"]["task_id"]
        async with asyncio.timeout(10):
            while not app.events.contains(
                "image_memory_waiting", fields={"task_id": queued_id}
            ):
                await asyncio.sleep(0.01)
        staged = app.events.select("chat_image_staged", after=staged_checkpoint)
        assert len(staged) == 1, "Queued multipart image has no owned staging lifecycle"
        staging_id = staged[0]["data"]["staging_id"]
        assert not app.events.contains(
            "chat_image_loaded", fields={"staging_id": staging_id}
        )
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
        assert app.events.contains(
            "chat_image_stage_released", fields={"staging_id": staging_id}
        )
        assert not app.events.contains(
            "chat_image_loaded", fields={"staging_id": staging_id}
        )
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
        admitted_checkpoint = app.events.checkpoint()
        uploaded = await asyncio.to_thread(
            multipart_image_upload, app, vault.name, "uploaded-success", image.data
        )
        assert uploaded.status_code == 200, uploaded.text
        assert (await app.wait_task(uploaded.json()["task"]["task_id"]))[
            "status"
        ] == "completed"
        from validation.support.authoring.delegate_image_delivery import image_payloads

        assert list(image_payloads(server.requests[-1])) == [image.data]
        native = store.get_history("uploaded-success", vault.name)
        assert native[0].parts[0].content[1].data == image.data
        admitted = app.events.select("chat_image_staged", after=admitted_checkpoint)
        assert len(admitted) == 1
        admitted_id = admitted[0]["data"]["staging_id"]
        assert app.events.contains(
            "chat_image_loaded", fields={"staging_id": admitted_id}
        )
        assert app.events.contains(
            "chat_image_stage_released", fields={"staging_id": admitted_id}
        )

        from PIL import Image

        pixel_path = vault / "many-pixels.jpg"
        with Image.new("RGB", (2048, 2048), color=(24, 80, 120)) as pixels:
            pixels.save(pixel_path, format="JPEG")
        original = pixel_path.read_bytes()
        before_pixel_run = len(server.requests)
        assert (
            app.request(
                "/api/system/settings/general/image_memory_budget_mb",
                "PUT",
                {"value": "136"},
            ).status_code
            == 200
        )
        refused_pixels = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": "pixel-refusal",
                "model": "session-ops-model",
                "prompt": "Inspect this image",
                "image_paths": ["many-pixels.jpg"],
            },
        )
        assert (
            refused_pixels["task"]["status"] == "failed"
        ), "Decoded pixels were omitted from admission"
        assert len(server.requests) == before_pixel_run
        assert (
            app.request(
                "/api/system/settings/general/image_memory_budget_mb",
                "PUT",
                {"value": "192"},
            ).status_code
            == 200
        )
        admitted_pixels = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": "pixel-admitted",
                "model": "session-ops-model",
                "prompt": "Inspect this image",
                "image_paths": ["many-pixels.jpg"],
            },
        )
        assert admitted_pixels["task"]["status"] == "completed"
        assert list(image_payloads(server.requests[-1])) == [original]
        assert pixel_path.read_bytes() == original

        for key, value in (
            ("compaction_type", "auto"),
            ("compaction_retained_turns", "1"),
            ("compaction_high_watermark_tokens", "1"),
            ("compaction_author_model", "session-ops-model"),
        ):
            assert (
                app.request(
                    f"/api/system/settings/general/{key}", "PUT", {"value": value}
                ).status_code
                == 200
            )
        before_compaction = len(server.requests)
        continued = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": "pixel-admitted",
                "model": "session-ops-model",
                "prompt": "Continue from the previous turn.",
            },
        )
        assert continued["task"]["status"] == "completed"
        assert len(server.requests) == before_compaction + 1, (
            "Automatic compaction sent an author request while its parent held "
            "the only image workload the allowance could fit"
        )
        assert store.get_latest_context_checkpoint("pixel-admitted", vault.name) is None
