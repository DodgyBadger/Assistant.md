"""Retry a genuinely interrupted provider stream without duplicating history."""

import json
from pathlib import Path

import pytest

from validation.support.application import Application
from validation.support.authoring.delegate_image_delivery import image_payloads
from validation.support.chat.chat_retry_provider import retry_provider
from validation.support.chat.chat_tasks import chat_turn
from validation.support.chat.session_ops_chat import configure_provider

pytestmark = pytest.mark.scenario


async def test_manual_retry_interrupted_chat(app: Application) -> None:
    vault = app.vault("ChatManualRetryVault")
    with retry_provider() as server:
        server.mode = "disconnect"
        await app.start()
        configure_provider(app, server)
        image = Path("validation/fixtures/files/test_image.jpg").read_bytes()
        image_path = vault / "retry-original.jpg"
        image_path.write_bytes(image)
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
                "/api/system/settings/general/model_stream_retries",
                method="PUT",
                data={"value": "0"},
            ).status_code
            == 200
        )
        session = "chat_manual_retry_session"
        prompt = "Retry this interrupted request."
        failed = await chat_turn(
            app,
            {
                "vault_name": vault.name,
                "prompt": prompt,
                "session_id": session,
                "model": "session-ops-model",
                "image_paths": ["retry-original.jpg"],
            },
        )
        assert failed["terminal_event"]["event"] == "error"
        detail = app.request(
            f"/api/chat/sessions/{session}", params={"vault_name": vault.name}
        )
        assert detail.status_code == 200
        failure = detail.json()["latest_failure"]
        assert failure["failure_kind"] == "transient_network"
        assert failure["retryable"] is True
        image_path.unlink()
        server.mode = "success"
        from validation.support.memory.image_storage_reads import image_blob_reads

        assert (
            app.request(
                "/api/system/settings/general/image_memory_budget_mb",
                "PUT",
                {"value": "16"},
            ).status_code
            == 200
        )
        before_refusal = len(server.requests)
        with image_blob_reads() as reads:
            refused = await app.request_async(
                f"/api/chat/sessions/{session}/retry",
                "POST",
                {"vault_name": vault.name},
            )
            if refused.status_code == 200:
                assert (await app.wait_task(refused.json()["task"]["task_id"]))[
                    "status"
                ] == "failed"
            else:
                assert 400 <= refused.status_code < 500
        assert not reads, "Retry loaded originals before capacity admission"
        assert len(server.requests) == before_refusal
        assert (
            app.request(
                "/api/system/settings/general/image_memory_budget_mb",
                "PUT",
                {"value": "768"},
            ).status_code
            == 200
        )
        before = len(server.requests)
        retry = await app.request_async(
            f"/api/chat/sessions/{session}/retry",
            method="POST",
            data={"vault_name": vault.name},
        )
        assert retry.status_code == 200, retry.text
        task_id = retry.json()["task"]["task_id"]
        assert (await app.wait_task(task_id))["status"] == "completed"
        replay = await app.request_async(f"/api/chat/tasks/{task_id}/events")
        assert (
            replay.status_code == 200
            and '"event": "done"' in replay.text
            and "recovered primary response" in replay.text
        )
        assert len(server.requests) == before + 1
        messages = server.requests[-1]["messages"]
        assert list(image_payloads(messages)) == [image]
        assert (
            sum(
                row.get("role") == "user" and prompt in json.dumps(row.get("content"))
                for row in messages
            )
            == 1
        )
        assert any(
            row.get("role") == "system"
            and failure["phase"] in json.dumps(row.get("content"))
            and failure["error_type"] in json.dumps(row.get("content"))
            for row in messages
        )
        app.evidence.save_json("manual-retry-provider-requests.json", server.requests)
        restored = app.request(
            f"/api/chat/sessions/{session}", params={"vault_name": vault.name}
        )
        assert restored.status_code == 200 and restored.json()["latest_failure"] is None
        rows = restored.json()["messages"]
        assert sum(row["role"] == "user" for row in rows) == 1
        assert sum(row["role"] == "assistant" for row in rows) == 1
        activity = app.request("/api/system/activity-log", params={"limit": 1000})
        assert activity.status_code == 200
        assert any(
            row.get("data", {}).get("event") == "chat_manual_retry_started"
            and row["data"].get("session_id") == session
            for row in activity.json()["entries"]
        )
