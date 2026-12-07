"""A real delegate's child model receives the requested embedded image bytes."""

import base64
import hashlib
import json

import pytest

from validation.support.application import Application
from validation.support.authoring.delegate_image_delivery import (
    image_payloads,
    image_provider,
    image_telemetry,
    seed_delegate_image,
)
from validation.support.authoring.delegate_inputs import invoke_delegate

pytestmark = pytest.mark.scenario


@pytest.mark.parametrize("corrupt_sibling", [False, True])
async def test_delegate_delivers_embedded_image_to_child_provider(
    app: Application,
    corrupt_sibling: bool,
) -> None:
    vault = app.vault("DelegateImageDeliveryVault")
    image = seed_delegate_image(app, vault)
    if corrupt_sibling:
        (vault / "images/broken.jpg").write_bytes(image[:-128])
        app.write(
            vault,
            "notes/0.md",
            "![Broken](../images/broken.jpg)\n![Valid](../images/test_image.jpg)\n",
        )
    await app.start()
    from core.runtime.state import get_runtime_context

    with image_provider(app) as server:
        model = app.request(
            "/api/system/models/code-tool-model",
            method="PUT",
            data={
                "provider": "code-tool-provider",
                "model_string": "code-tool-model",
                "capabilities": ["text", "vision"],
            },
        )
        assert model.status_code == 200, model.text
        with image_telemetry() as exporter:
            result = await invoke_delegate(
                vault,
                "delegate-image-delivery",
                {
                    "prompt": "Read notes/0.md and use the attached image.",
                    "model": "code-tool-model",
                    "tools": ["file_read"],
                },
            )
            assert result.metadata["status"] == "completed"
            audit_text = json.dumps(result.metadata["audit"])
            if repr(image[:32])[2:-1] in audit_text.replace("\\\\", "\\"):
                raise AssertionError("Delegate audit contains original binary data")
            jobs = await get_runtime_context().task_coordinator.list_tasks(
                kind="delegate"
            )
            assert len(jobs) == 1 and jobs[0].status == "completed"
            images = [
                payload
                for request in server.calls
                for payload in image_payloads(request["messages"])
            ]
            assert len(images) == 1, "Only the valid image may reach the child provider"
            assert any(
                hashlib.sha256(payload).digest() == hashlib.sha256(image).digest()
                for payload in images
            )
            assert any(row.get("stream") is True for row in server.calls)
            from validation.support.chat.chat_tasks import chat_turn

            direct = await chat_turn(
                app,
                {
                    "vault_name": vault.name,
                    "session_id": "image-telemetry-primary",
                    "prompt": "Inspect this attached image.",
                    "model": "code-tool-model",
                    "image_paths": ["images/test_image.jpg"],
                },
            )
            assert direct["task"]["status"] == "completed"
            assert list(image_payloads(server.calls[-1]["messages"])) == [image]
            reloaded = await chat_turn(
                app,
                {
                    "vault_name": vault.name,
                    "session_id": "image-telemetry-primary",
                    "prompt": "Continue reviewing the retained image.",
                    "model": "code-tool-model",
                },
            )
            assert reloaded["task"]["status"] == "completed"
            assert list(image_payloads(server.calls[-1]["messages"])) == [image]
            import logfire

            assert logfire.force_flush()
            messages = [
                value
                for span in exporter.exported_spans
                for key, value in (span.attributes or {}).items()
                if key
                in {
                    "gen_ai.input.messages",
                    "gen_ai.output.messages",
                    "pydantic_ai.all_messages",
                }
            ]
            rendered = json.dumps(messages)
            assert messages, "No real model telemetry was captured"
            if any(
                encoded in rendered
                for encoded in (
                    base64.b64encode(image).decode(),
                    base64.urlsafe_b64encode(image).decode(),
                )
            ):
                raise AssertionError("Model telemetry copied image payload bytes")
            assert "image/jpeg" in rendered, "Image metadata was lost from telemetry"
            assert (
                "Child completed." in rendered
            ), "Text responses were lost from telemetry"

            app.evidence.save_json(
                "delegate-image-delivery.json",
                {
                    "source_sha256": hashlib.sha256(image).hexdigest(),
                    "child_image_sha256": [
                        hashlib.sha256(payload).hexdigest() for payload in images
                    ],
                    "provider_requests": len(server.calls),
                },
            )
