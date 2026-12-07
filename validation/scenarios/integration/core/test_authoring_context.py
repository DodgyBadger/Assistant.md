"""Real authoring boundaries with controlled history and configured test-model inputs."""

from __future__ import annotations

from datetime import datetime

import pytest

from validation.support.application import Application
from validation.support.authoring.runtime import assembly_history, run_assembly

pytestmark = pytest.mark.scenario


async def test_history_assembly_groups_tool_exchange(app: Application) -> None:
    vault = app.vault("AuthoringContextAssemblyVault")
    await app.start()
    from core.authoring.runtime import WorkflowAuthoringHost

    session_id = "context_assembly_session"
    workflow_id = f"{vault.name}/chat/{session_id}"
    now = datetime(2026, 4, 7, 12, 0, 0)
    history = assembly_history()
    host = WorkflowAuthoringHost(
        workflow_id=workflow_id,
        vault_path=str(vault),
        reference_date=now,
        session_key=session_id,
        chat_session_id=session_id,
        message_history=history,
    )
    checkpoint = app.events.checkpoint()
    output = await run_assembly(
        app, workflow_id=workflow_id, code=AUTHORING_CONTEXT_ASSEMBLY_CODE, host=host
    )
    app.events.require(
        "authoring_retrieve_history_completed",
        after=checkpoint,
        workflow_id=workflow_id,
        item_count=5,
    )
    app.events.require(
        "authoring_assemble_context_completed",
        after=checkpoint,
        workflow_id=workflow_id,
        message_count=7,
        instruction_count=1,
    )
    assert (
        output["history_count"] == 5
    ), "Expected retrieved history to group tool exchange atomically"
    assert output["roles"] == [
        "system",
        "user",
        "assistant",
        "tool_exchange",
        "user",
        "assistant",
        "user",
    ], "Expected assembled context ordering to preserve instructions and history"
    assert (
        output["last_message"] == "What should happen next?"
    ), "Expected explicit context message appended last"
    assert output["instruction_seen"], "Expected explicit instruction to be preserved"
    assert output[
        "clean_history_text"
    ], "Expected retrieved history string rendering to omit raw provider payload fields"
    assert output[
        "tool_exchange_rendered"
    ], "Expected retrieved tool exchange string rendering to include useful prompt text"


AUTHORING_CONTEXT_ASSEMBLY_CODE = """
history_payload = await retrieve_history(scope="session", limit="all")
assembled = await assemble_context(
    history=[
        *history_payload.items,
        {"role": "user", "content": "What should happen next?"},
    ],
    instructions="Use exact text.",
)

roles = []
instruction_seen = False
for message in assembled.messages:
    try:
        roles.append(message.role)
        if "Use exact text." in message.content:
            instruction_seen = True
    except AttributeError:
        roles.append("tool_exchange")

{
    "history_count": history_payload.item_count,
    "roles": roles,
    "last_message": assembled.messages[-1].content,
    "instruction_seen": instruction_seen,
    "clean_history_text": all(
        "message={" not in item.text and "provider_response_id" not in item.text
        for item in history_payload.items
    ),
    "tool_exchange_rendered": any(
        "tool_exchange: file_read" in item.text
        and "Trig notes file contents" in item.text
        for item in history_payload.items
    ),
}
"""


async def test_image_history_roundtrip_preserves_native_payloads_and_tool_batches(
    app: Application,
) -> None:
    import base64
    from pathlib import Path

    from pydantic import TypeAdapter
    from pydantic_ai import BinaryContent
    from pydantic_ai.messages import (
        ModelMessage,
        ModelRequest,
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )

    from core.authoring.contracts import (
        AssembleContextResult,
        HistoryMessage,
        ToolExchangeBatch,
    )
    from core.authoring.runtime import WorkflowAuthoringHost, run_authoring_monty
    from core.chat.image_storage import image_slots
    from core.chat.tool_history import analyze_tool_history

    vault = app.vault("ImageHistoryAssemblyVault")
    await app.start()
    image = BinaryContent.from_path(Path("validation/fixtures/files/test_image.jpg"))
    history = [
        ModelRequest(
            parts=[
                UserPromptPart(
                    content=[
                        "Inspect the image.",
                        image,
                    ]
                )
            ]
        ),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="file_read",
                    args={"path": f"{i}.jpg"},
                    tool_call_id=str(i),
                )
                for i in range(2)
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="file_read",
                    tool_call_id=str(i),
                    content=[
                        f"Image {i}",
                        image,
                    ],
                )
                for i in range(2)
            ]
        ),
        ModelResponse(parts=[TextPart(content="Finished reviewing images.")]),
    ]
    from core.chat.history_service import ChatHistoryContext, ChatHistoryService
    from core.runtime.state import get_runtime_context

    store = get_runtime_context().chat_store
    store.ensure_session("image-roundtrip", vault.name, owner_principal_id="local-user")
    store.add_messages("image-roundtrip", vault.name, history)
    history = store.get_history("image-roundtrip", vault.name)
    exported = (
        ChatHistoryService(chat_store=store)
        .get_conversation_history(
            context=ChatHistoryContext(
                message_history=tuple(history),
                session_id="image-roundtrip",
                vault_name=vault.name,
                prefer_message_history=True,
            ),
            scope="session",
            native_payloads=True,
        )
        .to_dict()
    )
    assert [
        TypeAdapter(ModelMessage).validate_python(item["message"])
        for item in exported["items"]
    ] == history
    assert exported["items"][0]["message"]["parts"][0]["content"][1]["data"] == (
        base64.urlsafe_b64encode(image.data).decode()
    )
    host = WorkflowAuthoringHost(
        workflow_id=f"{vault.name}/context/image-roundtrip",
        vault_path=str(vault),
        reference_date=datetime(2026, 12, 6),
        chat_session_id="image-roundtrip",
        message_history=history,
        prefer_message_history=True,
    )
    from core.identity import LOCAL_USER_AUTHORITY, use_execution_authority
    from validation.support.memory.image_storage_reads import image_blob_reads

    stored_host = WorkflowAuthoringHost(
        workflow_id=host.workflow_id,
        vault_path=str(vault),
        reference_date=datetime(2026, 12, 6),
        chat_session_id="image-roundtrip",
        prefer_message_history=False,
    )
    with image_blob_reads() as reads:
        with use_execution_authority(LOCAL_USER_AUTHORITY):
            text_result = await run_authoring_monty(
                workflow_id=stored_host.workflow_id,
                host=stored_host,
                code='h = await retrieve_history(scope="session", limit="all")\n{"count": h.item_count, "text": h.items[0].text}',
            )
    assert text_result.value["count"] == 3
    assert "Inspect the image." in text_result.value["text"]
    assert not reads, "Text-only history selection loaded image originals"

    from core.authoring.context_manager import _history_item_to_model_messages
    from core.runtime.image_memory import image_work_scope

    # Passing selected records back without inspecting .message must hydrate only
    # at model assembly, under the operation's reservation.
    async with image_work_scope():
        with image_blob_reads() as selected_reads:
            with use_execution_authority(LOCAL_USER_AUTHORITY):
                selected = await run_authoring_monty(
                    workflow_id=stored_host.workflow_id,
                    host=stored_host,
                    code='h = await retrieve_history(scope="session", limit="all")\nawait assemble_context(history=h.items[:2])',
                )
            assert not selected_reads
            compiled = [
                message
                for item in selected.value.messages
                for message in _history_item_to_model_messages(item)
            ]
            assert compiled == history[:3]
            assert selected_reads, "Selected images never reached model assembly"

    with use_execution_authority(LOCAL_USER_AUTHORITY):
        result = await run_authoring_monty(
            workflow_id=host.workflow_id,
            host=host,
            code=IMAGE_HISTORY_ROUNDTRIP_CODE.replace(
                "EXPECTED_IMAGE_BASE64", base64.urlsafe_b64encode(image.data).decode()
            ),
        )
    assembled = result.value
    assert isinstance(assembled, AssembleContextResult)
    assert len(assembled.messages) == 3
    user = assembled.messages[1]
    batch = assembled.messages[2]
    assert isinstance(user, HistoryMessage)
    assert isinstance(batch, ToolExchangeBatch)
    adapter = TypeAdapter(ModelMessage)
    restored = [
        adapter.validate_python(payload)
        for payload in (user.message, batch.request_message, batch.response_message)
    ]
    assert restored == history[:3]
    assert analyze_tool_history(restored).ok
    for original_message, restored_message in zip(history[:3], restored, strict=True):
        original_images = list(image_slots(original_message))
        restored_images = list(image_slots(restored_message))
        for original_slot, restored_slot in zip(
            original_images, restored_images, strict=True
        ):
            assert (
                restored_slot[2].data is original_slot[2].data
            ), "Selecting history must reuse immutable original image buffers"
    projected = "\n".join(item.text for item in assembled.messages)
    for encoded in (base64.b64encode(image.data), base64.urlsafe_b64encode(image.data)):
        if encoded.decode() in projected:
            raise AssertionError("Authoring text contains encoded image data")
    assert "Inspect the image." in user.text
    assert "Image 0" in batch.text
    assert "image/jpeg" in batch.text


IMAGE_HISTORY_ROUNDTRIP_CODE = """
retrieved = await retrieve_history(scope="session", limit="all")
assert retrieved.item_count == 3
assert retrieved.items[0].message["parts"][0]["content"][0] == "Inspect the image."
assert retrieved.items[0].message["parts"][0]["part_kind"] == "user-prompt"
assert retrieved.items[0].message["parts"][0]["content"][1]["data"] == "EXPECTED_IMAGE_BASE64"
batch = retrieved.items[1]
assert len(batch.exchanges) == 2
assert batch.exchanges[0].tool_name == "file_read"
assert batch.exchanges[0].call_arguments["path"] == "0.jpg"
await assemble_context(
    history=[retrieved.items[0], batch],
    instructions="Preserve the selected image history.",
)
"""
