"""Shared chat-history service and conversation-history broker."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Protocol
from weakref import WeakSet

from pydantic import TypeAdapter
from pydantic_ai.messages import ModelMessage

from core.chat.chat_store import ChatStore, StoredChatMessage, StoredChatToolEvent
from core.chat.image_storage import message_payload_with_image_bytes
from core.runtime.image_memory import ImageMemoryLease, _current_lease
from core.utils.messages import (
    extract_role_and_text,
    run_slice,
    validate_model_message_payload,
)

_MODEL_MESSAGE_ADAPTER: TypeAdapter[ModelMessage] = TypeAdapter(ModelMessage)


@dataclass(frozen=True)
class ChatHistoryContext:
    """Runtime context for chat-history access adapters."""

    message_history: tuple[ModelMessage, ...] = ()
    session_id: str | None = None
    vault_name: str | None = None
    # Use caller-curated history for the active session instead of persisted storage.
    prefer_message_history: bool = False

    @classmethod
    def from_deps(cls, deps: Any) -> ChatHistoryContext:
        """Build chat-history context from a run deps object."""
        if deps is None:
            return cls()
        session_id = str(getattr(deps, "session_id", "") or "").strip() or None
        vault_name = str(getattr(deps, "vault_name", "") or "").strip() or None
        message_history = tuple(getattr(deps, "message_history", []) or ())
        return cls(
            message_history=message_history,
            session_id=session_id,
            vault_name=vault_name,
            prefer_message_history=bool(getattr(deps, "prefer_message_history", False)),
        )


@dataclass(frozen=True)
class ConversationHistoryItem:
    """One normalized conversation history item."""

    role: str
    content: str
    session_id: str | None = None
    run_id: str | None = None
    message_type: str | None = None
    sequence_index: int | None = None
    direction: str | None = None
    message: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    _message_loader: Callable[[], dict[str, Any]] | None = field(
        default=None, repr=False, compare=False
    )


@dataclass(frozen=True)
class ConversationHistoryResult:
    """Structured result from a conversation history lookup."""

    source: str
    scope: str
    session_id: str | None
    item_count: int
    items: tuple[ConversationHistoryItem, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Render as a plain dictionary suitable for JSON serialization."""
        return {
            "source": self.source,
            "scope": self.scope,
            "session_id": self.session_id,
            "item_count": self.item_count,
            "items": [_export_history_item(item) for item in self.items],
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class ConversationToolEventItem:
    """One normalized structured tool event item."""

    tool_call_id: str
    tool_name: str
    event_type: str
    created_at: str | None = None
    args: dict[str, Any] | None = None
    result_text: str | None = None
    result_metadata: dict[str, Any] = field(default_factory=dict)
    artifact_ref: str | None = None


@dataclass(frozen=True)
class ConversationToolEventResult:
    """Structured result from a tool-event lookup."""

    source: str
    scope: str
    session_id: str | None
    item_count: int
    items: tuple[ConversationToolEventItem, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Render as a plain dictionary suitable for JSON serialization."""
        return {
            "source": self.source,
            "scope": self.scope,
            "session_id": self.session_id,
            "item_count": self.item_count,
            "items": [asdict(item) for item in self.items],
        }


class ConversationHistoryProvider(Protocol):
    """Source-agnostic provider for conversation history."""

    @property
    def source_name(self) -> str: ...

    def get_history(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
        message_filter: str = "all",
        native_payloads: bool = False,
        metadata_only: bool = False,
    ) -> ConversationHistoryResult: ...

    def get_tool_events(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
    ) -> ConversationToolEventResult: ...


@dataclass(frozen=True)
class InMemoryConversationHistoryProvider:
    """Conversation history provider backed by the current in-memory chat state."""

    message_history: tuple[ModelMessage, ...]
    active_session_id: str | None = None

    source_name: str = "in_memory"

    def get_history(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
        message_filter: str = "all",
        native_payloads: bool = False,
        metadata_only: bool = False,
    ) -> ConversationHistoryResult:
        normalized_scope = _normalize_scope(scope)
        normalized_filter = _normalize_message_filter(message_filter)

        requested_session_id = (session_id or "").strip() or self.active_session_id
        if (
            session_id
            and self.active_session_id
            and session_id != self.active_session_id
        ):
            raise ValueError(
                "The current chat-history provider only exposes the active in-memory chat session"
            )

        if limit == "all":
            selected = list(self.message_history)
        else:
            selected = run_slice(
                list(self.message_history), _require_numeric_limit(limit)
            )
        selected = _filter_messages(selected, normalized_filter)

        items = tuple(
            _normalize_message(
                message,
                session_id=requested_session_id,
                native_payloads=native_payloads,
            )
            for message in selected
        )
        return ConversationHistoryResult(
            source=self.source_name,
            scope=normalized_scope,
            session_id=requested_session_id,
            item_count=len(items),
            items=items,
            metadata={
                "canonical_source": "message_history",
                "message_filter": normalized_filter,
            },
        )

    def get_tool_events(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
    ) -> ConversationToolEventResult:
        normalized_scope = _normalize_scope(scope)
        del limit
        requested_session_id = (session_id or "").strip() or self.active_session_id
        return ConversationToolEventResult(
            source=self.source_name,
            scope=normalized_scope,
            session_id=requested_session_id,
            item_count=0,
            items=(),
        )


@dataclass(frozen=True)
class SQLiteConversationHistoryProvider:
    """Conversation history provider backed by persisted chat session state."""

    store: ChatStore
    vault_name: str
    active_session_id: str | None = None

    source_name: str = "sqlite_chat_sessions"

    def get_history(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
        message_filter: str = "all",
        native_payloads: bool = False,
        metadata_only: bool = False,
    ) -> ConversationHistoryResult:
        normalized_scope = _normalize_scope(scope)
        normalized_filter = _normalize_message_filter(message_filter)

        requested_session_id = (session_id or "").strip() or self.active_session_id
        if not requested_session_id:
            return ConversationHistoryResult(
                source=self.source_name,
                scope=normalized_scope,
                session_id=None,
                item_count=0,
                items=(),
                metadata={
                    "canonical_source": "chat_messages",
                    "message_filter": normalized_filter,
                },
            )

        revision = self.store.get_session_history_revision(
            requested_session_id, self.vault_name
        )
        stored_messages = self.store.get_stored_messages(
            requested_session_id, self.vault_name, metadata_only=metadata_only
        )
        image_cache: dict[str, bytes] = {}
        stored_messages = _filter_stored_messages(stored_messages, normalized_filter)
        if limit != "all":
            numeric_limit = _require_numeric_limit(limit)
            stored_messages = stored_messages[-numeric_limit:]

        items = tuple(
            _normalize_stored_message(
                message,
                session_id=requested_session_id,
                native_payloads=native_payloads,
                message_loader=(
                    _StoredHistoryMessage(
                        self.store,
                        message,
                        requested_session_id,
                        self.vault_name,
                        revision,
                        image_cache,
                    )
                    if metadata_only and message.image_bytes
                    else None
                ),
            )
            for message in stored_messages
        )
        return ConversationHistoryResult(
            source=self.source_name,
            scope=normalized_scope,
            session_id=requested_session_id,
            item_count=len(items),
            items=items,
            metadata={
                "canonical_source": "chat_messages",
                "message_filter": normalized_filter,
            },
        )

    def get_tool_events(
        self,
        *,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
    ) -> ConversationToolEventResult:
        normalized_scope = _normalize_scope(scope)
        requested_session_id = (session_id or "").strip() or self.active_session_id
        if not requested_session_id:
            return ConversationToolEventResult(
                source=self.source_name,
                scope=normalized_scope,
                session_id=None,
                item_count=0,
                items=(),
            )

        resolved_limit = None if limit == "all" else _require_numeric_limit(limit)
        events = self.store.get_tool_events(
            requested_session_id,
            self.vault_name,
            limit=resolved_limit,
            committed_only=True,
        )
        items = tuple(_normalize_tool_event(event) for event in events)
        return ConversationToolEventResult(
            source=self.source_name,
            scope=normalized_scope,
            session_id=requested_session_id,
            item_count=len(items),
            items=items,
        )


class ChatHistoryService:
    """Broker for chat-history access primitives shared across adapters."""

    def __init__(self, *, chat_store: ChatStore | None = None):
        self.chat_store = chat_store or ChatStore()

    def get_conversation_history(
        self,
        *,
        context: ChatHistoryContext,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
        message_filter: str = "all",
        native_payloads: bool = False,
        metadata_only: bool = False,
    ) -> ConversationHistoryResult:
        provider = self.resolve_conversation_history_provider(
            context=context,
            session_id=session_id,
        )
        return provider.get_history(
            scope=scope,
            session_id=session_id,
            limit=limit,
            message_filter=message_filter,
            native_payloads=native_payloads,
            metadata_only=metadata_only,
        )

    def get_conversation_tool_events(
        self,
        *,
        context: ChatHistoryContext,
        scope: str,
        session_id: str | None = None,
        limit: int | str = "all",
    ) -> ConversationToolEventResult:
        provider = self.resolve_conversation_history_provider(
            context=context,
            session_id=session_id,
        )
        return provider.get_tool_events(
            scope=scope,
            session_id=session_id,
            limit=limit,
        )

    def resolve_conversation_history_provider(
        self,
        *,
        context: ChatHistoryContext,
        session_id: str | None = None,
    ) -> ConversationHistoryProvider:
        """Resolve the active conversation-history source for the runtime context."""
        requested_session_id = (session_id or "").strip() or context.session_id
        requested_active_session = (
            not session_id
            or not context.session_id
            or (session_id or "").strip() == context.session_id
        )
        if context.prefer_message_history and requested_active_session:
            return InMemoryConversationHistoryProvider(
                message_history=tuple(context.message_history or ()),
                active_session_id=requested_session_id,
            )
        if requested_session_id and context.vault_name:
            if (
                self.chat_store.get_message_count(
                    requested_session_id, context.vault_name
                )
                > 0
            ):
                return SQLiteConversationHistoryProvider(
                    store=self.chat_store,
                    vault_name=context.vault_name,
                    active_session_id=requested_session_id,
                )
        return InMemoryConversationHistoryProvider(
            message_history=tuple(context.message_history or ()),
            active_session_id=requested_session_id,
        )


def resolve_conversation_history_provider(
    *,
    message_history: list[ModelMessage] | tuple[ModelMessage, ...] | None,
    session_id: str | None,
    vault_name: str | None,
    chat_store: ChatStore | None = None,
    prefer_message_history: bool = False,
) -> ConversationHistoryProvider:
    """Compatibility wrapper for older direct provider resolution imports."""
    service = ChatHistoryService(chat_store=chat_store)
    return service.resolve_conversation_history_provider(
        context=ChatHistoryContext(
            message_history=tuple(message_history or ()),
            session_id=(session_id or "").strip() or None,
            vault_name=(vault_name or "").strip() or None,
            prefer_message_history=prefer_message_history,
        )
    )


def _normalize_scope(scope: str) -> str:
    normalized_scope = (scope or "").strip().lower() or "session"
    if normalized_scope != "session":
        raise ValueError("conversation history currently supports only scope='session'")
    return normalized_scope


def _require_numeric_limit(limit: int | str) -> int:
    if not isinstance(limit, int):
        raise ValueError("limit must be an integer or 'all'")
    return limit


def _normalize_message(
    message: ModelMessage,
    *,
    session_id: str | None,
    native_payloads: bool = False,
) -> ConversationHistoryItem:
    role, content = extract_role_and_text(message)
    run_id = getattr(message, "run_id", None)
    return ConversationHistoryItem(
        role=role,
        content=content,
        session_id=session_id,
        run_id=run_id,
        message_type=type(message).__name__,
        message=_dump_message_payload(message, native_payloads=native_payloads),
        metadata={
            "role": role,
            "run_id": run_id,
            "message_type": type(message).__name__,
        },
    )


def _normalize_stored_message(
    message: StoredChatMessage,
    *,
    session_id: str | None,
    native_payloads: bool = False,
    message_loader: Callable[[], dict[str, Any]] | None = None,
) -> ConversationHistoryItem:
    run_id = getattr(message.message, "run_id", None)
    return ConversationHistoryItem(
        role=message.role,
        content=message.content_text,
        session_id=session_id,
        run_id=run_id,
        _message_loader=message_loader,
        message_type=message.message_type,
        sequence_index=message.sequence_index,
        direction=message.direction,
        message=_dump_message_payload(message.message, native_payloads=native_payloads)
        or {},
        metadata={
            "role": message.role,
            "run_id": run_id,
            "message_type": message.message_type,
            "sequence_index": message.sequence_index,
            "direction": message.direction,
            "created_at": message.created_at,
        },
    )


def _normalize_message_filter(message_filter: str) -> str:
    normalized = (message_filter or "").strip().lower() or "all"
    if normalized not in {"all", "exclude_tools", "only_tools"}:
        raise ValueError(
            "message_filter must be one of: all, exclude_tools, only_tools"
        )
    return normalized


def _filter_messages(
    messages: list[ModelMessage], message_filter: str
) -> list[ModelMessage]:
    if message_filter == "all":
        return list(messages)
    if message_filter == "exclude_tools":
        return [message for message in messages if not _message_has_tool_parts(message)]
    return [message for message in messages if _message_has_tool_parts(message)]


def _filter_stored_messages(
    messages: list[StoredChatMessage], message_filter: str
) -> list[StoredChatMessage]:
    if message_filter == "all":
        return list(messages)
    if message_filter == "exclude_tools":
        return [
            message
            for message in messages
            if not _message_has_tool_parts(message.message)
        ]
    return [message for message in messages if _message_has_tool_parts(message.message)]


def _message_has_tool_parts(message: ModelMessage) -> bool:
    for part in getattr(message, "parts", ()) or ():
        if getattr(part, "part_kind", None) in {"tool-call", "tool-return"}:
            return True
    return False


def _normalize_tool_event(event: StoredChatToolEvent) -> ConversationToolEventItem:
    return ConversationToolEventItem(
        tool_call_id=event.tool_call_id,
        tool_name=event.tool_name,
        event_type=event.event_type,
        created_at=event.created_at or None,
        args=_load_json_object(event.args_json),
        result_text=event.result_text,
        result_metadata=_load_json_object(event.result_metadata_json) or {},
        artifact_ref=event.artifact_ref,
    )


def _load_json_object(raw_value: str | None) -> dict[str, Any] | None:
    if not raw_value:
        return None
    try:
        parsed = json.loads(raw_value)
    except Exception:
        return {"raw": raw_value}
    if isinstance(parsed, dict):
        return parsed
    return {"value": parsed}


def _load_json_value(raw_value: str | None) -> Any:
    if not raw_value:
        return None
    try:
        return json.loads(raw_value)
    except Exception:
        return raw_value


def _dump_message_payload(
    message: ModelMessage, *, native_payloads: bool = False
) -> dict[str, Any] | None:
    if native_payloads:
        # Do not silently downgrade image-bearing selection to text on failure.
        return message_payload_with_image_bytes(message)
    try:
        payload = _MODEL_MESSAGE_ADAPTER.dump_python(message, mode="json")
    except Exception:
        return None
    return payload if isinstance(payload, dict) else {"value": payload}


def json_message_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Encode a native/Python message projection for explicit JSON inspection."""
    message = validate_model_message_payload(payload)
    encoded = _dump_message_payload(message)
    if encoded is None:
        raise ValueError("Unable to serialize conversation message payload")
    return encoded


@dataclass
class _StoredHistoryMessage:
    store: ChatStore
    row: StoredChatMessage
    session_id: str
    vault_name: str
    revision: int
    image_cache: dict[str, bytes]
    _payload: dict[str, Any] | None = field(default=None, init=False)
    _charged: WeakSet[ImageMemoryLease] = field(default_factory=WeakSet, init=False)

    def __call__(self) -> dict[str, Any]:
        lease = _current_lease.get()
        if lease is None or not lease.active:
            raise RuntimeError(
                "Native stored history requires an admitted authoring/model operation"
            )
        if lease not in self._charged:
            lease.ensure(lease.original_bytes + self.row.image_bytes)
            self._charged.add(lease)
        if (
            self.store.get_session_history_revision(self.session_id, self.vault_name)
            != self.revision
        ):
            raise ValueError(
                "Stored history changed during selection; retry the operation"
            )
        if self._payload is None:
            native = self.store.hydrate_stored_messages(
                [self.row], image_cache=self.image_cache
            )[0]
            self._payload = message_payload_with_image_bytes(native.message)
        return self._payload


def _export_history_item(item: ConversationHistoryItem) -> dict[str, Any]:
    value = {
        entry.name: getattr(item, entry.name)
        for entry in fields(item)
        if not entry.name.startswith("_")
    }
    payload = (
        item._message_loader() if item._message_loader is not None else item.message
    )
    value["message"] = json_message_payload(payload) if payload is not None else None
    return value
