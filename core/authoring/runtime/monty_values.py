"""Expose only registered authoring values through Monty's explicit object policy."""

from collections.abc import Callable
from dataclasses import fields
from functools import wraps
from inspect import isawaitable
from typing import Any

from pydantic_monty import ClassInstance

from core.authoring.contracts import (
    AssembleContextResult,
    HistoryMessage,
    RetrievedHistoryResult,
    ToolExchange,
    ToolExchangeBatch,
)
from core.chat.history_service import json_message_payload

# These values preserve native history, which may contain large image payloads
# in several fields. Monty's session-owned references round-trip the original
# host objects; only fields a script actually reads need to cross the boundary.
_LAZY_HISTORY_TYPES = frozenset(
    {
        AssembleContextResult,
        HistoryMessage,
        RetrievedHistoryResult,
        ToolExchange,
        ToolExchangeBatch,
    }
)


class _AuthoringInstance(ClassInstance):
    def __init__(self, value: Any, convert: Callable[[Any], Any]) -> None:
        self._convert = convert
        self._history_value = value
        self._has_message_payloads = type(value) in {
            HistoryMessage,
            ToolExchange,
            ToolExchangeBatch,
        }
        lazy_history = type(value) in _LAZY_HISTORY_TYPES
        public_fields = (
            tuple(
                field.name for field in fields(value) if not field.name.startswith("_")
            )
            if lazy_history
            else None
        )
        super().__init__(
            value,
            eager_attrs=None if lazy_history else "all",
            lazy_attrs=public_fields,
            allowed_methods="all",
        )

    def convert_value(self, name: str, value: Any) -> Any:
        if (
            self._has_message_payloads
            and name in {"message", "request_message", "response_message"}
            and isinstance(value, dict)
        ):
            loader = getattr(self._history_value, f"_{name}_loader", None)
            if loader is not None:
                value = loader()
            value = json_message_payload(value)
        return self._convert(value)


class MontyValueConverter:
    """Retain the host's explicit type allowlist across inputs and helper results."""

    def __init__(self, registered_types: tuple[type, ...]) -> None:
        self._registered_types = frozenset(registered_types)

    def convert(self, value: Any) -> Any:
        if type(value) in self._registered_types:
            return _AuthoringInstance(value, self.convert)
        if isinstance(value, dict):
            return {key: self.convert(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.convert(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.convert(item) for item in value)
        return value

    def wrap_function(self, function: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(function)
        async def call(*args: Any, **kwargs: Any) -> Any:
            result = function(*args, **kwargs)
            if isawaitable(result):
                result = await result
            return self.convert(result)

        return call
