"""Multipart input and surface event collection for chat API journeys."""

import asyncio


def oversized_image_upload(app, vault_name):
    response = app.controller.get_api_test_client().post(
        "/api/chat/tasks",
        data={
            "vault_name": vault_name,
            "prompt": "Describe this oversized image.",
            "tools": "[]",
            "model": "test",
        },
        files={"images": ("too-large.png", b"x" * (1024 * 1024 + 1), "image/png")},
    )
    app.evidence.append(
        "chat-upload.jsonl",
        {
            "filename": "too-large.png",
            "bytes": 1024 * 1024 + 1,
            "status": response.status_code,
            "response": response.json(),
        },
    )
    return response


async def collect_surface_events(task_id):
    from core.chat.surface_adapter import subscribe_chat_surface_events

    async with asyncio.timeout(30):
        return [event async for event in subscribe_chat_surface_events(task_id)]


def multipart_image_upload(app, vault_name, session_id, image):
    """Submit a real multipart upload through the application HTTP boundary."""
    return app.controller.get_api_test_client().post(
        "/api/chat/tasks",
        data={
            "vault_name": vault_name,
            "session_id": session_id,
            "prompt": "Inspect this uploaded original.",
            "model": "session-ops-model",
        },
        files={"images": ("original.jpg", image, "image/jpeg")},
    )


def aggregate_image_upload(app, vault_name):
    """Two individually permitted parts exceed the configured aggregate cap."""
    return app.controller.get_api_test_client().post(
        "/api/chat/tasks",
        data={"vault_name": vault_name, "prompt": "Inspect uploads", "model": "test"},
        files=[
            ("images", (name, b"x" * (600 * 1024), "image/jpeg"))
            for name in ("first.jpg", "second.jpg")
        ],
    )


def open_staged_image_handles(app):
    """Observe real open temporary files, including unlinked anonymous files."""
    from pathlib import Path

    directory = str(app.root / "system/staging/chat-images") + "/"
    handles = []
    for descriptor in Path("/proc/self/fd").iterdir():
        try:
            target = str(descriptor.readlink())
        except FileNotFoundError:
            continue
        if target.startswith(directory):
            handles.append(int(descriptor.name))
    return handles
