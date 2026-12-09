"""Bounded isolated-world observations and single-use native DOM actions."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from playwright.async_api import CDPSession, Error
from pydantic import Field, TypeAdapter, ValidationError

from .action_diagnostics import current_action_diagnostics
from .operations import BrowserOperations

ActionOperation = Literal["click", "fill", "select", "scroll"]
_SCRIPT = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
_CREDENTIALS = Path(__file__).with_name("credentials.js").read_text(encoding="utf-8")
_CREDENTIAL_GUARD = (
    Path(__file__).with_name("credential_guard.js").read_text(encoding="utf-8")
)


class _NavigationInterruptedRelease(TimeoutError):
    """A consumed observation can be released after stopping navigation."""


class BrowserInteractionError(RuntimeError):
    """Only bounded domain reasons may cross the action/logging boundary."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        self.reason = reason
        if message is None:
            if reason in {"action_uncertain", "browser_unresponsive"}:
                message = f"Browser operation completion is uncertain ({reason}); inspect the website state before another write. Do not repeat the action automatically."
            else:
                message = f"Browser interaction {reason}; read a fresh observation before retrying"
        super().__init__(message)


class BrowserReadDeadline(BrowserInteractionError):
    """A navigation readiness deadline, with service-attested retained state."""

    def __init__(
        self,
        browser_id: str,
        page_id: str,
        retained_url: str,
        *,
        page_retained: bool,
        help_eligible: bool,
    ) -> None:
        self.browser_id = browser_id
        self.page_id = page_id
        self.retained_url = retained_url
        self.page_retained = page_retained
        self.help_eligible = help_eligible and page_retained
        message = (
            "Browser read deadline; read the current page without a URL to inspect retained state before retrying navigation."
            if page_retained
            else "Browser read deadline; no usable page was retained. Open a new URL to continue."
        )
        super().__init__("read_deadline", message)

    def metadata(self) -> dict[str, str | bool]:
        data: dict[str, str | bool] = {
            "page_retained": self.page_retained,
            "help_eligible": self.help_eligible,
        }
        if self.page_retained:
            data.update(
                browser_id=self.browser_id,
                page_id=self.page_id,
                retained_url=self.retained_url,
            )
        return data


class BrowserActionUncertain(BrowserInteractionError):
    """A dispatched action may have completed; its reference cannot be reused."""

    def __init__(self) -> None:
        super().__init__("action_uncertain")

    def metadata(self) -> dict[str, bool]:
        return {
            "help_eligible": False,
            "completion_uncertain": True,
            "requires_inspection": True,
        }


@dataclass(frozen=True)
class BrowserDocument:
    frame_id: str
    loader_id: str
    web_document: bool


@dataclass(frozen=True)
class BrowserOption:
    value: Annotated[str, Field(max_length=80)]
    label: Annotated[str, Field(max_length=80)]
    disabled: bool
    selected: bool


@dataclass(frozen=True)
class BrowserElement:
    ref: Annotated[str, Field(max_length=128)]
    tag: Annotated[str, Field(max_length=16)]
    label: Annotated[str, Field(max_length=120)]
    options: Annotated[list[BrowserOption], Field(max_length=60)]
    checked: bool | None


@dataclass(frozen=True)
class PageView:
    observation_ref: Annotated[str, Field(max_length=128)]
    text: Annotated[str, Field(max_length=12000)]
    elements: Annotated[list[BrowserElement], Field(max_length=60)]
    truncated: bool


_VIEW = TypeAdapter(PageView)


class PageObservation:
    def __init__(self, connection: CDPSession, browser_id: str, page_id: str) -> None:
        self._connection = connection
        self._messages = BrowserOperations[dict[str, Any]]()
        self._releases = BrowserOperations[None]()
        self._identity = f"{browser_id}.{page_id}"
        self._prefix: str | None = None
        self._group: str | None = None
        self._object: str | None = None
        self.broken = False

    async def invalidate(
        self,
        *,
        release_timeout: asyncio.Timeout | None = None,
        navigation_started: Callable[[], bool] | None = None,
    ) -> None:
        try:
            await self._dispose_snapshot(release_timeout, navigation_started)
        except _NavigationInterruptedRelease:
            raise
        except (Error, TimeoutError):
            self.broken = True
            raise BrowserInteractionError("browser_unresponsive") from None
        except asyncio.CancelledError:
            if self._group is None:
                self.broken = True
            raise

    async def _dispose_snapshot(
        self,
        release_timeout: asyncio.Timeout | None,
        navigation_started: Callable[[], bool] | None,
    ) -> None:
        group, object_id = self._group, self._object
        self._prefix = self._group = self._object = None
        if group is None:
            return
        diagnostics = current_action_diagnostics.get()

        def preserve_consumed_group() -> bool:
            if (
                object_id is None
                and navigation_started is not None
                and navigation_started()
            ):
                self._group = group
                return True
            return False

        primary: BaseException | None = None
        try:
            if object_id is not None:
                async with asyncio.timeout(1):
                    await self._send(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": object_id,
                            "functionDeclaration": "function() { this.dispose(); }",
                            "returnByValue": True,
                        },
                    )
        except Error:
            # Navigation destroys the isolated execution world and its observer.
            pass
        except BaseException as exc:
            primary = exc
            if diagnostics is not None:
                diagnostics.failed(
                    exc, phase="observation_cleanup", command="Runtime.callFunctionOn"
                )
        try:
            async with release_timeout or asyncio.timeout(1):
                await self._send("Runtime.releaseObjectGroup", {"objectGroup": group})
        except asyncio.CancelledError:
            if not isinstance(primary, asyncio.CancelledError):
                if primary is None:
                    preserve_consumed_group()
                raise
        except (Error, TimeoutError) as error:
            if primary is None:
                if isinstance(error, TimeoutError) and preserve_consumed_group():
                    # Preserve the consumed group for the next inspection.
                    # Releasing the same CDP group is safe after the stop.
                    raise _NavigationInterruptedRelease from None
                if diagnostics is not None:
                    diagnostics.failed(
                        error,
                        phase="observation_cleanup",
                        command="Runtime.releaseObjectGroup",
                    )
                raise
        if primary is not None:
            raise primary

    async def read(self) -> PageView:
        try:
            async with asyncio.timeout(3):
                try:
                    return await self._read()
                except BrowserInteractionError as error:
                    if error.reason != "document_changed":
                        raise
                return await self._read()
        except TimeoutError as error:
            diagnostics = current_action_diagnostics.get()
            if diagnostics is not None:
                diagnostics.failed(error, command=diagnostics.last_command)
            self.broken = True
            raise BrowserInteractionError("browser_unresponsive") from None
        except asyncio.CancelledError:
            self.broken = True
            raise
        except BrowserInteractionError as error:
            if error.reason != "document_changed":
                self.broken = True
            raise

    async def _read(self) -> PageView:
        await self.invalidate()
        document = await self.document_identity(timeout=None)
        self._prefix = f"{self._identity}.{uuid4().hex}"
        self._group = uuid4().hex
        try:
            world = await self._send(
                "Page.createIsolatedWorld",
                {
                    "frameId": document.frame_id,
                    "worldName": "AssistantMD observations",
                    "grantUniveralAccess": False,
                },
            )
            result = await self._send(
                "Runtime.evaluate",
                {
                    "expression": f"({_SCRIPT})({json.dumps(self._prefix)}, ({_CREDENTIALS}))",
                    "contextId": world["executionContextId"],
                    "objectGroup": self._group,
                },
            )
            self._object = result.get("result", {}).get("objectId")
            if not self._object or "exceptionDetails" in result:
                raise BrowserInteractionError("observation_failed")
            result = await self._send(
                "Runtime.callFunctionOn",
                {
                    "objectId": self._object,
                    "functionDeclaration": "function() { return this.view; }",
                    "returnByValue": True,
                },
            )
            return _VIEW.validate_python(result["result"]["value"])
        except (Error, KeyError, ValidationError, BrowserInteractionError) as error:
            diagnostics = current_action_diagnostics.get()
            failed_command = diagnostics.last_command if diagnostics else None
            current = await self.document_identity()
            if current.web_document and (
                current.frame_id != document.frame_id
                or current.loader_id != document.loader_id
            ):
                await self.invalidate()
                raise BrowserInteractionError("document_changed") from None
            if diagnostics is not None:
                diagnostics.failed(error, command=failed_command)
            raise BrowserInteractionError("observation_failed") from None

    async def act(
        self, operation: ActionOperation, reference: str, value: str, scroll_y: int
    ) -> bool:
        prefix = self._prefix
        if prefix is None or self._object is None or not reference.startswith(prefix):
            raise BrowserInteractionError("stale_reference")
        if operation == "scroll":
            if reference != prefix:
                raise BrowserInteractionError("stale_reference")
            index = None
        else:
            suffix = reference.removeprefix(prefix + ".")
            if (
                not reference.startswith(prefix + ".")
                or not suffix.isascii()
                or not suffix.isdecimal()
                or len(suffix) > 2
            ):
                raise BrowserInteractionError("stale_reference")
            index = int(suffix)
        self._prefix = None
        diagnostics = current_action_diagnostics.get()
        if diagnostics is not None:
            diagnostics.phase = "dispatch"
            diagnostics.dispatch = "unconfirmed"
        acknowledged = False
        primary: BaseException | None = None
        try:
            async with asyncio.timeout(3):
                response = await self._send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": self._object,
                        "functionDeclaration": "function(request) { return this.act(request); }",
                        "arguments": [
                            {
                                "value": {
                                    "operation": operation,
                                    "index": index,
                                    "value": value,
                                    "scroll_y": scroll_y,
                                }
                            }
                        ],
                        "returnByValue": True,
                    },
                )
            reason = response.get("result", {}).get("value")
            if not isinstance(reason, str) or reason not in {
                "completed",
                "navigating",
                "stale_reference",
                "sensitive_target",
                "blocked_target",
                "invalid_value",
                "unsupported_target",
            }:
                raise BrowserInteractionError("action_uncertain")
            # The isolated action disposes of the observer before dispatch or
            # rejection. An acknowledged action leaves only the object group
            # for the next inspection, after any navigation has settled.
            self._object = None
            if reason in {"completed", "navigating"}:
                acknowledged = True
                if diagnostics is not None:
                    diagnostics.dispatch = "acknowledged"
                return reason == "navigating"
            if diagnostics is not None:
                diagnostics.dispatch = "rejected"
            raise BrowserInteractionError(reason)
        except Error as error:
            if diagnostics is not None:
                diagnostics.failed(error, command="Runtime.callFunctionOn")
            raise BrowserInteractionError("action_uncertain") from None
        except TimeoutError as error:
            if diagnostics is not None:
                diagnostics.failed(error, command="Runtime.callFunctionOn")
            try:
                await self.stop_loading()
            except BaseException as exc:
                primary = exc
                raise
            raise BrowserInteractionError("action_uncertain") from None
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if not acknowledged:
                try:
                    await self.invalidate()
                except asyncio.CancelledError:
                    if not isinstance(primary, asyncio.CancelledError):
                        raise
                except BrowserInteractionError:
                    if not isinstance(primary, asyncio.CancelledError):
                        raise

    async def close(self) -> None:
        try:
            if not self.broken:
                await self.invalidate()
        except BrowserInteractionError:
            pass
        finally:
            try:
                async with asyncio.timeout(2):
                    await self._releases.run(self._connection.detach())
            except Error:
                pass

    async def _send(
        self, method: str, parameters: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        diagnostics = current_action_diagnostics.get()
        if diagnostics is not None:
            diagnostics.last_command = method
        return await self._messages.run(self._connection.send(method, parameters))

    async def stop_loading(self) -> None:
        try:
            async with asyncio.timeout(1):
                await self._send("Page.stopLoading")
        except (Error, TimeoutError) as error:
            diagnostics = current_action_diagnostics.get()
            if diagnostics is not None:
                diagnostics.failed(
                    error, phase="stop_loading", command="Page.stopLoading"
                )
            self.broken = True
            raise BrowserInteractionError("browser_unresponsive") from None
        except asyncio.CancelledError:
            self.broken = True
            raise

    async def credentials_clear(self) -> bool:
        """Inspect bounded accessible frame documents; export only booleans."""
        try:
            async with asyncio.timeout(3):
                tree = await self._send("Page.getFrameTree")
                frames = self._credential_frames(tree["frameTree"])
                if frames is None:
                    raise BrowserInteractionError("handback_unavailable")
                for frame_id in frames:
                    world = await self._send(
                        "Page.createIsolatedWorld",
                        {
                            "frameId": frame_id,
                            "worldName": "AssistantMD handback guard",
                            "grantUniveralAccess": False,
                        },
                    )
                    result = await self._send(
                        "Runtime.evaluate",
                        {
                            "expression": f"({_CREDENTIAL_GUARD})(({_CREDENTIALS}))",
                            "contextId": world["executionContextId"],
                            "returnByValue": True,
                        },
                    )
                    verdict = result.get("result", {}).get("value")
                    if "exceptionDetails" in result:
                        raise BrowserInteractionError("handback_unavailable")
                    if verdict == "credentials_pending":
                        return False
                    if verdict != "clear":
                        raise BrowserInteractionError("handback_unavailable")
                final_tree = await self._send("Page.getFrameTree")
                if frames != self._credential_frames(final_tree["frameTree"]):
                    raise BrowserInteractionError("handback_unavailable")
                return True
        except (Error, TimeoutError, KeyError, TypeError, ValueError):
            raise BrowserInteractionError("handback_unavailable") from None

    @staticmethod
    def _credential_frames(tree: dict[str, Any]) -> dict[str, str] | None:
        pending = [tree]
        frames: dict[str, str] = {}
        while pending:
            if len(pending) + len(frames) > 8:
                return None
            item = pending.pop()
            frame = item["frame"]
            frame_id, loader = frame["id"], frame["loaderId"]
            if (
                not isinstance(frame_id, str)
                or not isinstance(loader, str)
                or len(frame_id) > 128
                or len(loader) > 128
                or frame_id in frames
            ):
                return None
            frames[frame_id] = loader
            pending.extend(item.get("childFrames", []))
        return frames or None

    async def document_identity(self, *, timeout: float | None = 1) -> BrowserDocument:
        """A history/hash event does not change the committed loader identity."""
        try:
            async with asyncio.timeout(timeout):
                result = await self._send("Page.getFrameTree")
            frame = result["frameTree"]["frame"]
            frame_id, loader_id = frame["id"], frame["loaderId"]
            if (
                not isinstance(frame_id, str)
                or not isinstance(loader_id, str)
                or len(frame_id) > 128
                or len(loader_id) > 128
            ):
                raise ValueError("Invalid browser document identity")
            url = frame.get("url")
            web_document = (
                isinstance(url, str)
                and url.startswith(("http://", "https://"))
                and not frame.get("unreachableUrl")
            )
            return BrowserDocument(frame_id, loader_id, bool(web_document))
        except (Error, TimeoutError, KeyError, TypeError, ValueError) as error:
            diagnostics = current_action_diagnostics.get()
            if diagnostics is not None:
                diagnostics.failed(error, command="Page.getFrameTree")
            self.broken = True
            raise BrowserInteractionError("browser_unresponsive") from None
        except asyncio.CancelledError:
            self.broken = True
            raise
