"""Bounded activity metadata for one agent browser action."""

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal


@dataclass
class ActionDiagnostics:
    phase: str = "target_validation"
    dispatch: Literal["not_attempted", "unconfirmed", "rejected", "acknowledged"] = (
        "not_attempted"
    )
    last_command: str | None = None
    failed_command: str | None = None
    error_type: str | None = None
    main_frame_navigation_seen: bool = False
    main_document_http_status: int | None = None
    main_document_request_failed: bool = False
    page_crashed: bool = False
    page_closed: bool = False

    def failed(
        self,
        error: BaseException,
        *,
        phase: str | None = None,
        command: str | None = None,
    ) -> None:
        if phase is not None:
            self.phase = phase
        self.failed_command = command
        self.error_type = type(error).__name__

    def activity_metadata(self) -> dict[str, str | int | bool | None]:
        return {
            "phase": self.phase,
            "dispatch": self.dispatch,
            "failed_command": self.failed_command,
            "error_type": self.error_type,
            "main_frame_navigation_seen": self.main_frame_navigation_seen,
            "main_document_http_status": self.main_document_http_status,
            "main_document_request_failed": self.main_document_request_failed,
            "page_crashed": self.page_crashed,
            "page_closed": self.page_closed,
        }


current_action_diagnostics: ContextVar[ActionDiagnostics | None] = ContextVar(
    "browser_action_diagnostics", default=None
)
