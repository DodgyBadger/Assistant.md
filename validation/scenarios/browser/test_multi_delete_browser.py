"""The real approval card exposes one normalized recursive deletion selection."""

import asyncio

import pytest
from playwright.async_api import expect

from validation.support.browser.browser_sessions import load_thread, thread
from validation.support.chat.chat_tasks import chat_turn
from validation.support.chat.code_tool_chat import (
    code_tool_provider,
    configure_provider,
)
from validation.support.chat.inline_edit_reviews import request_review
from validation.support.vault.file_tools import copy_image_fixture

pytestmark = pytest.mark.scenario


async def test_multi_delete_card_reviews_effective_selection_before_deleting(
    browser_app, ui
):
    app, vault = browser_app.app, browser_app.vault
    app.write(vault, "Archive/a.md", "reviewed note")
    app.write(vault, "Loose.md", "loose note")
    (vault / "Archive/Empty").mkdir()
    # Only the remote provider is controlled; real chat, deferred review, DOM,
    # submission, file mutation and persistence handle the operation.
    with code_tool_provider() as server:
        configure_provider(app, server)
        review = await request_review(
            app,
            server,
            vault.name,
            "browser-multi-delete",
            {
                "operation": "delete",
                "paths": ["Archive", "Archive/a.md", "Archive", "Loose.md"],
            },
        )
        await load_thread(ui, browser_app, "browser-multi-delete")
        card = ui.locator(f'[data-deferred-review-card="{review["artifact_ref"]}"]')
        await expect(card).to_be_visible()
        targets = card.get_by_role("listitem")
        await expect(targets).to_have_count(2)
        await expect(targets.filter(has_text="Archive")).to_have_count(1)
        await expect(targets.filter(has_text="Loose.md")).to_have_count(1)
        await expect(targets.filter(has_text="Archive/a.md")).to_have_count(0)
        assert (vault / "Archive/a.md").exists() and (vault / "Loose.md").exists()
        await card.get_by_role("button", name="Approve", exact=True).click()
        async with ui.expect_response("**/submit") as submitted:
            await card.locator("[data-deferred-review-submit]").click()
        response = await submitted.value
        assert response.status == 200
        payload = await response.json()
        assert (await app.wait_task(payload["task"]["task_id"]))[
            "status"
        ] == "completed"
        assert not (vault / "Archive").exists() and not (vault / "Loose.md").exists()


async def test_image_capacity_refusal_keeps_review_retry_available(browser_app, ui):
    from core.runtime.state import get_runtime_context

    app, vault = browser_app.app, browser_app.vault
    session_id = "browser-capacity-review"
    other_session_id = "unrelated-session"
    image_path = "images/test_image.jpg"
    target = vault / "reviewed.md"
    copy_image_fixture(vault)
    thread(browser_app, other_session_id, [("Independent conversation", "Ready.")])

    # Only the model is controlled. A real image-bearing turn creates a review,
    # and both submissions exercise actual admission and file-write handling.
    with code_tool_provider() as server:
        configure_provider(app, server)
        configured = app.request(
            "/api/system/models/code-tool-model",
            "PUT",
            {
                "provider": "code-tool-provider",
                "model_string": "code-tool-model",
                "capabilities": ["text", "vision"],
            },
        )
        assert configured.status_code == 200, configured.text
        server.tool_name = "file_write"
        server.arguments = {
            "operation": "write",
            "path": target.name,
            "content": "Reviewed file content",
        }
        original_turn = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "session_id": session_id,
                "prompt": "Propose a new note for this image.",
                "model": "code-tool-model",
                "chat_mode": "inline_edit",
                "image_paths": [image_path],
            },
        )
        assert original_turn["task"]["status"] == "completed"
        (review,) = (
            event
            for event in original_turn["events"]
            if event["event"] == "review_required"
        )
        card = ui.locator(f'[data-deferred-review-card="{review["artifact_ref"]}"]')
        approval = card.get_by_role("button", name="Approve", exact=True)
        submit = card.locator("[data-deferred-review-submit]")
        feedback = ui.locator(".message-error")
        await load_thread(ui, browser_app, session_id)
        await expect(approval).to_be_enabled()

        limited = app.request(
            "/api/system/settings/general/image_memory_budget_mb",
            "PUT",
            {"value": "132"},
        )
        assert limited.status_code == 200, limited.text
        # A competing image lease fills the available memory, and 64 real
        # admissions fill the waiting queue so this request cannot join it.
        memory = get_runtime_context().image_memory
        competing_lease = memory.acquire_sync(1)
        competing_waiters = [asyncio.create_task(memory.acquire(1)) for _ in range(64)]
        try:
            await asyncio.sleep(0)
            await approval.click()
            async with ui.expect_response("**/submit") as refused:
                await submit.click()
            refusal = await refused.value
            assert refusal.status == 200
            refused_task_id = (await refusal.json())["task"]["task_id"]
            refused_task = await app.wait_task(refused_task_id)
        finally:
            for waiter in competing_waiters:
                waiter.cancel()
            await asyncio.gather(*competing_waiters, return_exceptions=True)
            competing_lease.close()
        assert refused_task["status"] == "failed"
        assert app.events.contains(
            "execution_task_failed",
            fields={
                "task_id": refused_task_id,
                "error_type": "ImageMemoryCapacityError",
            },
        )
        assert len(server.calls) == 1 and not target.exists()
        await expect(approval).to_be_enabled()
        await expect(feedback).to_be_visible()

        await load_thread(ui, browser_app, other_session_id)
        await expect(
            ui.get_by_text("Independent conversation", exact=True)
        ).to_be_visible()
        await expect(feedback).to_have_count(0)
        await load_thread(ui, browser_app, session_id)
        await approval.click()
        async with ui.expect_response("**/submit") as retried:
            await submit.click()
        retry = await retried.value
        assert retry.status == 200
        retry_task_id = (await retry.json())["task"]["task_id"]
        assert (await app.wait_task(retry_task_id))["status"] == "completed"
        assert target.read_text() == "Reviewed file content"
