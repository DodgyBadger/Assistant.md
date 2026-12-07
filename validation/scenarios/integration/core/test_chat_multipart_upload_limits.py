"""Oversized multipart chat images fail before a task is created."""

import asyncio

import pytest

from validation.support.application import Application
from validation.support.chat.chat_surface_journeys import (
    aggregate_image_upload,
    open_staged_image_handles,
    oversized_image_upload,
)

pytestmark = pytest.mark.scenario


async def test_oversized_multipart_image_creates_no_task(app: Application) -> None:
    vault = app.vault("ChatMultipartUploadLimitsVault")
    await app.start()
    updated = app.request(
        "/api/system/settings/general/chunking_max_image_mb_per_image",
        method="PUT",
        data={"value": "1"},
    )
    assert updated.status_code == 200
    before = app.request("/api/tasks", params={"kind": "chat"})
    assert before.status_code == 200
    checkpoint = app.events.checkpoint()
    response = await asyncio.to_thread(oversized_image_upload, app, vault.name)
    assert response.status_code == 413
    assert "ChatImageUploadTooLarge" in response.text
    after = app.request("/api/tasks", params={"kind": "chat"})
    assert after.status_code == 200
    assert len(after.json()["tasks"]) == len(before.json()["tasks"])

    created = app.events.select("chat_image_stage_created", after=checkpoint)
    assert len(created) == 1
    assert app.events.contains(
        "chat_image_stage_released",
        fields={"staging_id": created[0]["data"]["staging_id"]},
    )
    assert not app.events.select("chat_image_loaded", after=checkpoint)
    assert not open_staged_image_handles(app)

    for setting, value in (
        ("chunking_max_image_mb_per_image", "2"),
        ("chunking_max_image_mb_total", "1"),
    ):
        assert (
            app.request(
                f"/api/system/settings/general/{setting}", "PUT", {"value": value}
            ).status_code
            == 200
        )
    checkpoint = app.events.checkpoint()
    combined = await asyncio.to_thread(aggregate_image_upload, app, vault.name)
    assert combined.status_code == 413
    assert combined.json()["error"] == "ChatImageUploadTotalTooLarge"
    created = app.events.select("chat_image_stage_created", after=checkpoint)
    assert len(created) == 2
    for stage in created:
        assert app.events.contains(
            "chat_image_stage_released",
            fields={"staging_id": stage["data"]["staging_id"]},
        )
    assert not app.events.select("chat_image_loaded", after=checkpoint)
    assert not open_staged_image_handles(app)
    assert len(
        app.request("/api/tasks", params={"kind": "chat"}).json()["tasks"]
    ) == len(before.json()["tasks"])
