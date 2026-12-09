"""
Browser tool backed by Playwright for extraction and retained interaction.

Provides conservative browser-driven extraction for pages where simple crawlers
or extract APIs fail, especially on JavaScript-heavy sites. Browser policy is
deliberately narrow: downloads are blocked, local/private network targets are
blocked. Extraction is isolated per call; interactive contexts belong to a chat.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from markdownify import markdownify as html_to_markdown
from playwright.async_api import Browser, BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic_ai.messages import ToolReturn
from pydantic_ai.tools import Tool

from core.browser.driver import BrowserDriver
from core.browser.environment import browser_environment
from core.browser.handoff import HandoffReason
from core.browser.network import BrowserNetworkError
from core.browser.observation import (
    BrowserActionUncertain,
    BrowserInteractionError,
    BrowserReadDeadline,
)
from core.browser.operations import BrowserOperations, finish_cleanup
from core.browser.service import BrowserAdmissionError
from core.logger import UnifiedLogger
from core.runtime.resources import read_cgroup_memory_status
from core.runtime.state import get_runtime_context
from core.settings import (
    get_browser_navigation_timeout_seconds,
    get_browser_selector_timeout_seconds,
    get_default_api_timeout,
)
from core.web.errors import WebUrlPolicyError
from core.web.security import (
    sanitize_url_for_log,
    sanitize_urls_in_text_for_log,
)

from .base import BaseTool, ToolRecoveryPolicy
from .failures import classify_exception, tool_failure_return

logger = UnifiedLogger(tag="browser-tool")


class _BrowserExtractionError(RuntimeError):
    def __init__(
        self, message: str, *, phase: str, error_type: str, exit_signal: str | None
    ) -> None:
        super().__init__(message)
        self.diagnostics = {
            "phase": phase,
            "error_type": error_type,
            "exit_signal": exit_signal,
        }


class BrowserTool(BaseTool):
    """Playwright-backed browser tool for targeted extraction with strict network guards."""

    _MAX_LINKS = 20
    _ROOT_SELECTORS = ("main", "article", "[role='main']", "body")
    _FALLBACK_CANDIDATE_SELECTORS = ("section", "div", "article", "main", "table", "td")
    _VALID_WAIT_UNTIL = {"load", "domcontentloaded", "networkidle"}
    _BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
    _ALLOWED_HTTP_METHODS = {"GET", "HEAD"}
    _MAX_EXTRACTED_TEXT_CHARS = 40_000
    _MAX_FALLBACK_HTML_CHARS = 120_000
    _MIN_PRIMARY_TEXT_CHARS = 500

    @staticmethod
    def _get_process_rss_bytes() -> int | None:
        """Return the current process RSS in bytes when available."""
        status_path = Path("/proc/self/status")
        try:
            for line in status_path.read_text(encoding="utf-8").splitlines():
                if not line.startswith("VmRSS:"):
                    continue
                parts = line.split()
                if len(parts) < 2:
                    return None
                return int(parts[1]) * 1024
        except OSError:
            return None
        return None

    @classmethod
    def _log_event(cls, event: str, **data: Any) -> None:
        """Emit browser lifecycle events to both activity and validation logs."""
        original_urls: list[tuple[str, str]] = []
        for key, value in data.items():
            if isinstance(value, str) and (key == "url" or key.endswith("_url")):
                original_urls.append((value, sanitize_url_for_log(value)))
                data[key] = sanitize_url_for_log(value)
        error = data.get("error")
        if isinstance(error, str):
            for original, sanitized in original_urls:
                if original:
                    error = error.replace(original, sanitized)
            data["error"] = error
        goal = data.pop("goal", None)
        if isinstance(goal, str) and goal:
            data["goal_chars"] = len(goal)
        rss_bytes = cls._get_process_rss_bytes()
        if rss_bytes is not None:
            data.setdefault("memory_rss_bytes", rss_bytes)
        memory = read_cgroup_memory_status()
        if memory.current_bytes is not None:
            data.setdefault("cgroup_memory_current_bytes", memory.current_bytes)
        if memory.max_bytes is not None:
            data.setdefault("cgroup_memory_max_bytes", memory.max_bytes)
        if memory.events:
            data.setdefault("cgroup_memory_events", memory.events)
        logger.add_sink("validation").info(event, data=data)

    @classmethod
    def get_tool(cls, vault_path: str | None = None) -> Tool:
        """Get the Playwright-backed browser tool."""

        async def browser(
            *,
            url: str = "",
            interactive: bool = False,
            operation: Literal[
                "read", "close", "click", "fill", "select", "scroll", "handoff"
            ] = "read",
            handoff_reason: HandoffReason = "sign_in",
            reference: str = "",
            value: str = "",
            scroll_y: int = 0,
            goal: str = "",
            wait_until: str = "domcontentloaded",
            wait_for_selector: str = "",
            extract_selector: str = "",
            include_links: bool = False,
        ) -> str | ToolReturn:
            """Read rendered web content or interact with this chat's retained browser.

                        :param url: Page URL to open; omit to read the retained interactive page
                        :param interactive: Retain an isolated browser context for this chat; required for actions, handoff and close
                        :param operation: Read, act, close, or hand off this chat's browser for a brief human authorization step
                        :param handoff_reason: Human-only step needed: sign_in, credential or verification
                        :param reference: Exact element ref from the latest observation; observation_ref for scroll
                        :param value: Ordinary text or option value for fill/select; never secret credentials
                        :param scroll_y: Scroll distance in pixels, between -800 and 800
                        :param goal: Extraction-only short goal to guide target selection
                        :param wait_until: Extraction-only navigation readiness event
                        :param wait_for_selector: Extraction-only optional selector to wait for after navigation
                        :param extract_selector: Extraction-only optional selector to extract instead of the main content area
                        :param include_links: Extraction-only flag for a short list of visible links

            Policy notes:
                        - Use public http/https URLs; local/private network targets are blocked.
                        - Redirects or subrequests to local/private network targets are blocked.
                        - Extraction allows only read-oriented HTTP methods (`GET`, `HEAD`); interactive forms can submit writes.
                        - Downloads are blocked.
                        - Interactive state is retained within its authorized chat until closed or inactivity expiry.
                        - Human credentials and verification codes belong only in the private browser viewer.
                        - Briefly explain the needed human step before calling handoff; the call waits for Return control.
                        - A successful handoff result means control is already back with you. Acknowledge it, omit url to inspect the retained page, and continue existing instructions; do not request a separate chat confirmation.
                        - Returned control alone does not establish that authentication succeeded.
                        - Close can terminate this chat's browser while human control is held; it cancels the old waiting task and discards the context.
                        - If human_control_active is reported, request handoff to resume human help, or close before opening a fresh URL; reloading chat does not reset ownership.
            """
            try:
                service = get_runtime_context().browser
                # Explicit cleanup cannot be blocked by the ordinary browsing
                # call budget; authority and current-chat checks still apply.
                if not (interactive and operation == "close"):
                    service.record_call()
                if interactive:
                    if (
                        operation == "click"
                        or operation == "fill"
                        or operation == "select"
                        or operation == "scroll"
                    ):
                        if url:
                            raise BrowserInteractionError("invalid_action")
                        return json.dumps(
                            asdict(
                                await service.act_current(
                                    operation, reference, value, scroll_y
                                )
                            ),
                            ensure_ascii=False,
                        )
                    if reference or value or scroll_y:
                        raise BrowserInteractionError("invalid_action")
                    if operation == "handoff":
                        if url:
                            raise BrowserInteractionError("invalid_action")
                        returned = await service.handoff_current(handoff_reason)
                        return json.dumps(
                            {
                                **asdict(returned),
                                "control_owner": "agent",
                                "next_action": "inspect_retained_page",
                                "message": (
                                    "The user selected Return control. The human handoff "
                                    "has ended and you have browser control again. "
                                    "Acknowledge the return and read the retained page "
                                    "without a URL to check the outcome. Continue the "
                                    "requested task if next steps remain; otherwise ask "
                                    "for new instructions. No separate chat confirmation "
                                    "is needed. Authentication is not yet verified."
                                ),
                            }
                        )
                    if operation == "close":
                        return json.dumps(await service.close_current())
                    return json.dumps(
                        asdict(await service.read_current(url)), ensure_ascii=False
                    )
                if operation != "read":
                    raise BrowserAdmissionError(
                        "invalid_operation", "Closing requires interactive=true."
                    )
                cls._log_event(
                    "tool_invoked",
                    tool="browser",
                    url=url,
                    goal=goal.strip() or None,
                    wait_until=wait_until,
                    wait_for_selector=wait_for_selector.strip() or None,
                    extract_selector=extract_selector.strip() or None,
                    include_links=include_links,
                )
                with service.reserve():
                    return await cls._browse(
                        url=url,
                        goal=goal,
                        wait_until=wait_until,
                        wait_for_selector=wait_for_selector,
                        extract_selector=extract_selector,
                        include_links=include_links,
                    )
            except Exception as exc:  # pylint: disable=broad-except
                safe_error = sanitize_urls_in_text_for_log(
                    str(exc) or type(exc).__name__
                )
                if url:
                    safe_error = safe_error.replace(url, sanitize_url_for_log(url))
                cls._log_event(
                    "browser_navigation_failed",
                    tool="browser",
                    url=url,
                    result_type=cls._extract_result_type(safe_error),
                    error=safe_error,
                    **(
                        exc.diagnostics
                        if isinstance(exc, _BrowserExtractionError)
                        else {}
                    ),
                )
                safe_exc = RuntimeError(safe_error)
                recovery_metadata: dict[str, str | bool] = (
                    {"help_eligible": False} if interactive else {}
                )
                if interactive and isinstance(
                    exc, BrowserReadDeadline | BrowserActionUncertain
                ):
                    recovery_metadata.update(exc.metadata())
                return tool_failure_return(
                    tool_name="browser",
                    message=cls._format_error(safe_error),
                    classification=classify_exception(
                        safe_exc,
                        phase=(
                            "browser_action"
                            if interactive
                            and operation in {"click", "fill", "select", "scroll"}
                            else "browser_navigation"
                        ),
                    ),
                    metadata={
                        "url": sanitize_url_for_log(url),
                        **recovery_metadata,
                        **(
                            {"reason": exc.reason}
                            if isinstance(
                                exc, BrowserAdmissionError | BrowserInteractionError
                            )
                            else {}
                        ),
                    },
                )

        return Tool(
            browser,
            name="browser",
            description=(
                "Read rendered web pages or interact with a browser retained for this chat. "
                "Prefer web_extract for ordinary readable pages. Use interactive=true when "
                "interaction or authentication is needed, and operation=handoff for brief "
                "human sign-in, credential entry or verification. Explain the needed step "
                "before handoff; the call waits until Return control is pressed. On success "
                "you already have control back: acknowledge it, inspect the retained page "
                "without a URL, and continue existing instructions. Do not ask for a separate "
                "chat confirmation. Never pass secret credentials as tool "
                "arguments. Read __virtual_docs__/tools/browser.md for operations, "
                "references and recovery rules."
            ),
        )

    @classmethod
    async def _browse(
        cls,
        *,
        url: str,
        goal: str,
        wait_until: str,
        wait_for_selector: str,
        extract_selector: str,
        include_links: bool,
    ) -> str:
        await cls._validate_url(url)
        normalized_wait_until = cls._validate_wait_until(wait_until)

        timeout_ms, selector_timeout_ms = cls._get_timeout_settings()

        try:
            driver = BrowserDriver()
            operations = BrowserOperations[None]()
            try:
                playwright = await driver.start()
                extraction = await cls._run_browser_session(
                    playwright=playwright,
                    operations=operations,
                    temporary_directory=driver.temporary_directory,
                    url=url,
                    normalized_wait_until=normalized_wait_until,
                    timeout_ms=timeout_ms,
                    selector_timeout_ms=selector_timeout_ms,
                    wait_for_selector=wait_for_selector,
                    extract_selector=extract_selector,
                    include_links=include_links,
                )
            finally:
                primary = sys.exception()
                try:
                    await driver.close(operations)
                except BaseException as cleanup_error:
                    if not driver.cleanup_confirmed:
                        get_runtime_context().browser.quarantine_cleanup()
                    if primary is None or not isinstance(cleanup_error, Exception):
                        raise
                    primary.add_note(
                        f"Browser driver cleanup failed: {type(cleanup_error).__name__}"
                    )
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                f"result_type: timeout\nnavigation timed out after {timeout_ms} ms"
            ) from exc
        except PlaywrightError as exc:
            raise cls._translate_playwright_error(exc, phase="extraction") from None

        cls._log_event(
            "browser_navigation_succeeded",
            tool="browser",
            url=url,
            final_url=extraction["final_url"],
            status_code=extraction["status_code"],
        )
        cls._log_event(
            "browser_extraction_succeeded",
            tool="browser",
            url=url,
            selector=extraction["selector"],
            root_strategy=extraction["root_strategy"],
            title=extraction["title"],
            include_links=include_links,
            content_chars=len(extraction["content"]),
            link_count=len(extraction["links"]),
        )

        return cls._format_result(
            url=url,
            final_url=extraction["final_url"],
            status_code=extraction["status_code"],
            title=extraction["title"],
            selector=extraction["selector"],
            goal=goal,
            content=extraction["content"],
            links=extraction["links"],
        )

    @classmethod
    def _get_timeout_settings(cls) -> tuple[int, int]:
        """Return bounded navigation and selector timeouts in milliseconds."""
        navigation_timeout_ms = min(
            max(int(get_default_api_timeout() * 1000), 1_000),
            max(int(get_browser_navigation_timeout_seconds() * 1000), 1_000),
        )
        selector_timeout_ms = min(
            navigation_timeout_ms,
            max(int(get_browser_selector_timeout_seconds() * 1000), 1_000),
        )
        return navigation_timeout_ms, selector_timeout_ms

    @classmethod
    async def _run_browser_session(
        cls,
        *,
        playwright: Any,
        operations: BrowserOperations[None],
        temporary_directory: Path,
        url: str,
        normalized_wait_until: str,
        timeout_ms: int,
        selector_timeout_ms: int,
        wait_for_selector: str,
        extract_selector: str,
        include_links: bool,
    ) -> dict[str, Any]:
        """Launch a browser session, navigate, extract a region, and return structured results."""
        # Use Chromium's newer headless mode for closer parity with full browser behavior.
        cls._log_event("browser_session_launch_started", tool="browser", url=url)
        proxy_url = await get_runtime_context().browser.proxy_url()
        try:
            browser_instance = await playwright.chromium.launch(
                headless=True,
                channel="chromium",
                chromium_sandbox=True,
                env=browser_environment(temporary_directory=temporary_directory),
                proxy={"server": proxy_url, "bypass": "<-loopback>"},
                args=[
                    "--disable-quic",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                ],
            )
        except PlaywrightTimeoutError:
            raise
        except PlaywrightError as exc:
            raise cls._translate_playwright_error(exc, phase="launch") from None
        context = None
        try:
            cls._log_event("browser_session_launch_completed", tool="browser", url=url)
            context = await browser_instance.new_context(
                accept_downloads=False, service_workers="block"
            )
            page = await context.new_page()
            page.set_default_timeout(timeout_ms)
            await context.route("**/*", cls._route_request)
            from core.browser.session import block_websocket

            await context.route_web_socket("**/*", block_websocket)
            response = await page.goto(
                url,
                wait_until=normalized_wait_until,
                timeout=timeout_ms,
            )
            cls._log_event(
                "browser_navigation_response_received",
                tool="browser",
                url=url,
                final_url=page.url,
                status_code=response.status if response else None,
            )
            if wait_for_selector.strip():
                await cls._wait_for_selector(
                    page=page,
                    selector=wait_for_selector.strip(),
                    timeout_ms=selector_timeout_ms,
                )

            locator, target_selector, root_strategy = await cls._resolve_target_region(
                page=page,
                extract_selector=extract_selector,
            )
            cls._log_event(
                "browser_extraction_started",
                tool="browser",
                url=url,
                selector=target_selector,
                root_strategy=root_strategy,
                include_links=include_links,
            )
            extracted = await cls._extract_region(
                locator=locator,
                include_links=include_links,
            )
            final_url = page.url
            await cls._validate_url(final_url)
            cls._log_event(
                "browser_extraction_completed",
                tool="browser",
                url=url,
                final_url=final_url,
                selector=target_selector,
                root_strategy=root_strategy,
                content_chars=len(extracted["content"]),
                link_count=len(extracted["links"]),
            )
            return {
                "final_url": final_url,
                "status_code": response.status if response else None,
                "title": (await page.title()).strip(),
                "selector": target_selector,
                "root_strategy": root_strategy,
                "content": extracted["content"],
                "links": extracted["links"],
            }
        finally:
            primary = sys.exception()
            try:
                await finish_cleanup(
                    asyncio.create_task(
                        cls._close_transient(context, browser_instance, operations)
                    )
                )
            except Exception as cleanup_error:
                if primary is None:
                    raise
                primary.add_note(
                    f"Browser session cleanup failed: {type(cleanup_error).__name__}"
                )
            else:
                cls._log_event("browser_session_closed", tool="browser", url=url)

    @staticmethod
    async def _close_transient(
        context: BrowserContext | None,
        browser: Browser,
        operations: BrowserOperations[None],
    ) -> None:
        failures: list[str] = []
        for resource in (context, browser):
            if resource is None:
                continue
            try:
                async with asyncio.timeout(2):
                    await operations.run(resource.close())
            except Exception as error:
                failures.append(type(error).__name__)
        if failures:
            raise RuntimeError(
                "Browser session cleanup is unconfirmed: " + ", ".join(failures)
            )

    @classmethod
    async def _resolve_target_region(
        cls,
        *,
        page: Any,
        extract_selector: str,
    ) -> tuple[Any, str, str]:
        """Resolve the locator and metadata for the extraction target."""
        if extract_selector.strip():
            target_selector = extract_selector.strip()
            await cls._ensure_selector_present(
                page=page,
                selector=target_selector,
            )
            return (
                page.locator(target_selector).first,
                target_selector,
                "explicit_selector",
            )
        return await cls._resolve_best_root(page)

    @staticmethod
    def _translate_playwright_error(
        exc: PlaywrightError, *, phase: Literal["launch", "extraction"]
    ) -> _BrowserExtractionError:
        """Map Playwright errors into stable tool-facing error messages."""
        message = str(exc)
        headline = message.partition("\n")[0]
        signal = re.search(
            r"^[ \t]*(?:- )?\[pid=\d+\] <process did exit: "
            r"exitCode=(?:null|-?\d+), signal=(SIG[A-Z0-9]{1,16})>$",
            message,
            re.MULTILINE,
        )
        exit_signal = signal[1] if signal else None
        if "Executable doesn't exist" in headline:
            summary = (
                "result_type: error\nBrowser runtime is missing. Install the Playwright "
                "Chromium bundle for this environment with `python -m playwright install "
                "--with-deps chromium`, or rebuild the container image with browser "
                "binaries included."
            )
        elif "Download is starting" in headline:
            summary = (
                "result_type: download\nURL initiates a download instead of rendering an HTML page. "
                "Try a different document URL; selector retries will not help."
            )
        elif "ERR_BLOCKED_BY_CLIENT" in headline:
            summary = (
                "result_type: blocked\nNavigation was blocked by browser policy. "
                "Local/private network targets and related redirects are not allowed."
            )
        elif exit_signal is not None:
            summary = (
                f"result_type: error\nChromium exited during {phase} ({exit_signal})."
            )
        else:
            network_error = re.search(r"\bnet::(ERR_[A-Z0-9_]{1,60})\b", headline)
            detail = f" ({network_error[1]})" if network_error else ""
            summary = f"result_type: error\nBrowser {phase} failed{detail}."
        return _BrowserExtractionError(
            summary,
            phase=phase,
            error_type=type(exc).__name__,
            exit_signal=exit_signal,
        )

    @classmethod
    async def _resolve_best_root(cls, page: Any) -> tuple[Any, str, str]:
        """Choose the best extraction root using semantic selectors first, then a content heuristic."""
        for selector in cls._ROOT_SELECTORS[:-1]:
            locator = page.locator(selector).first
            if await locator.count():
                return locator, selector, "semantic_selector"

        best_handle = await page.evaluate_handle(
            """(candidateSelectors) => {
                const isVisible = (el) => {
                    const style = window.getComputedStyle(el);
                    if (!style) return true;
                    if (style.display === 'none' || style.visibility === 'hidden') return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };

                const normalize = (text) => (text || '').replace(/\\s+/g, ' ').trim();
                const seen = new Set();
                let best = null;

                for (const selector of candidateSelectors) {
                    const elements = document.querySelectorAll(selector);
                    for (const el of elements) {
                        if (seen.has(el) || !isVisible(el)) continue;
                        seen.add(el);

                        const text = normalize(el.innerText || '');
                        if (text.length < 400) continue;

                        const links = el.querySelectorAll('a[href]').length;
                        const paras = el.querySelectorAll('p').length;
                        const headings = el.querySelectorAll('h1,h2,h3,h4,h5,h6').length;
                        const controls = el.querySelectorAll('button,input,select,textarea').length;
                        const idClass = `${el.id || ''} ${typeof el.className === 'string' ? el.className : ''}`.toLowerCase();
                        const textNodes = Math.max(text.length / 80, 1);
                        const linkDensity = links / textNodes;

                        let score = text.length;
                        score += paras * 180;
                        score += headings * 220;
                        score -= links * 18;
                        score -= controls * 120;
                        score -= linkDensity * 900;
                        score -= Math.max(0, links - 80) * 45;
                        score -= Math.max(0, headings - 40) * 35;

                        if (paras === 0 && links > 50) score -= 3000;

                        if (el.tagName === 'ARTICLE' || el.tagName === 'MAIN') score += 800;
                        if (idClass.includes('content')) score += 500;
                        if (idClass.includes('article')) score += 400;
                        if (idClass.includes('section')) score += 250;

                        if (
                            idClass.includes('nav') ||
                            idClass.includes('menu') ||
                            idClass.includes('sidebar') ||
                            idClass.includes('search') ||
                            idClass.includes('toolbar') ||
                            idClass.includes('breadcrumb') ||
                            idClass.includes('footer') ||
                            idClass.includes('header') ||
                            idClass.includes('toc') ||
                            idClass.includes('contents')
                        ) {
                            score -= 2200;
                        }

                        if (!best || score > best.score) {
                            best = { element: el, score };
                        }
                    }
                }

                return best ? best.element : document.body;
            }""",
            list(cls._FALLBACK_CANDIDATE_SELECTORS),
        )
        locator = page.locator("body")
        target_selector = "body"
        locator = best_handle.as_element()
        if locator is None:
            await best_handle.dispose()
            return page.locator("body").first, "body", "body_fallback"
        element_locator = locator
        tag_name = (
            await element_locator.evaluate("(node) => node.tagName.toLowerCase()")
        ).strip()
        element_id = (await element_locator.evaluate("(node) => node.id || ''")).strip()
        class_name = (
            await element_locator.evaluate(
                "(node) => typeof node.className === 'string' ? node.className : ''"
            )
        ).strip()
        target_selector = cls._describe_element_selector(
            tag_name, element_id, class_name
        )
        return element_locator, target_selector, "heuristic_fallback"

    @classmethod
    async def _extract_region(
        cls, *, locator: Any, include_links: bool
    ) -> dict[str, Any]:
        """Extract compact content and optional links from a selected page region."""
        payload = await locator.evaluate(
            """(node, options) => {
                const { includeLinks, maxTextChars, maxHtmlChars, minPrimaryTextChars } = options;
                const clone = node.cloneNode(true);
                clone.querySelectorAll('script,style,noscript,template').forEach(
                    (element) => element.remove()
                );
                const blockTags = new Set([
                    'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'BR', 'CAPTION', 'CODE',
                    'DD', 'DIV', 'DL', 'DT', 'FIELDSET', 'FIGCAPTION', 'FIGURE', 'FOOTER',
                    'FORM', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'HEADER', 'HR', 'LI', 'MAIN',
                    'NAV', 'OL', 'P', 'PRE', 'SECTION', 'TABLE', 'TBODY', 'TD', 'TH', 'THEAD',
                    'TR', 'UL'
                ]);
                const normalizeWhitespace = (text) => (text || '')
                    .replace(/\\u00a0/g, ' ')
                    .replace(/\\r\\n?/g, '\\n')
                    .replace(/[ \\t]+/g, ' ')
                    .replace(/ *\\n */g, '\\n')
                    .replace(/\\n{3,}/g, '\\n\\n')
                    .trim();
                const appendTruncationNotice = (text, notice) => {
                    const base = normalizeWhitespace(text);
                    return base ? `${base}\\n\\n${notice}` : notice;
                };
                const extractStructuredText = (root) => {
                    const lines = [];
                    const pushLine = (value = '') => {
                        lines.push(value);
                    };
                    const visit = (current) => {
                        if (current.nodeType === Node.TEXT_NODE) {
                            const text = normalizeWhitespace(current.textContent || '');
                            if (text) {
                                lines.push(text);
                            }
                            return;
                        }
                        if (current.nodeType !== Node.ELEMENT_NODE) {
                            return;
                        }

                        const element = current;
                        const tagName = element.tagName || '';
                        if (tagName === 'BR') {
                            pushLine('');
                            return;
                        }
                        const isBlock = blockTags.has(tagName);
                        if (isBlock && lines.length && lines[lines.length - 1] !== '') {
                            pushLine('');
                        }

                        if (tagName === 'PRE') {
                            const preText = (element.textContent || '').replace(/\\r\\n?/g, '\\n').trim();
                            if (preText) {
                                lines.push('```');
                                lines.push(preText);
                                lines.push('```');
                            }
                        } else {
                            for (const child of element.childNodes) {
                                visit(child);
                            }
                        }

                        if (tagName === 'LI') {
                            let index = lines.length - 1;
                            while (index >= 0 && lines[index] === '') {
                                index--;
                            }
                            if (index >= 0 && !lines[index].startsWith('- ')) {
                                lines[index] = `- ${lines[index]}`;
                            }
                        }

                        if (isBlock && lines.length && lines[lines.length - 1] !== '') {
                            pushLine('');
                        }
                    };

                    visit(root);
                    return normalizeWhitespace(lines.join('\\n'));
                };
                let text = extractStructuredText(clone);
                let textTruncated = false;
                if (text.length > maxTextChars) {
                    text = text.slice(0, maxTextChars).trimEnd();
                    text = appendTruncationNotice(
                        text,
                        '*Content truncated for compact extraction.*'
                    );
                    textTruncated = true;
                }
                let html = '';
                let htmlTruncated = false;
                if (text.length < minPrimaryTextChars) {
                    html = (clone.innerHTML || '').trim();
                    if (html.length > maxHtmlChars) {
                        html = `${html.slice(0, maxHtmlChars).trimEnd()}<!-- truncated -->`;
                        htmlTruncated = true;
                    }
                }
                const links = includeLinks
                    ? Array.from(clone.querySelectorAll('a[href]'))
                        .slice(0, 20)
                        .map((anchor) => ({
                            text: (anchor.innerText || anchor.textContent || '').trim(),
                            href: anchor.href || anchor.getAttribute('href') || '',
                        }))
                        .filter((item) => item.href)
                    : [];
                return { html, htmlTruncated, links, text, textTruncated };
            }""",
            {
                "includeLinks": include_links,
                "maxTextChars": cls._MAX_EXTRACTED_TEXT_CHARS,
                "maxHtmlChars": cls._MAX_FALLBACK_HTML_CHARS,
                "minPrimaryTextChars": cls._MIN_PRIMARY_TEXT_CHARS,
            },
        )
        text = cls._clean_extracted_text(str(payload.get("text", "")).strip())
        html = str(payload.get("html", "")).strip()
        cls._log_event(
            "browser_extraction_payload_captured",
            tool="browser",
            text_chars=len(text),
            text_truncated=bool(payload.get("textTruncated")),
            html_chars=len(html),
            html_truncated=bool(payload.get("htmlTruncated")),
            raw_link_count=len(payload.get("links", [])),
            include_links=include_links,
        )
        content = text
        if len(content) < cls._MIN_PRIMARY_TEXT_CHARS and html:
            markdown = html_to_markdown(html, heading_style="ATX")
            content = cls._clean_extracted_text(markdown)
            if bool(payload.get("htmlTruncated")) and content:
                content = cls._append_truncation_notice(content)
        links = cls._format_links(payload.get("links", [])) if include_links else []
        if not content:
            content = "*No extractable content found in the selected region.*"
        return {"content": content, "links": links}

    @classmethod
    def _clean_extracted_text(cls, text: str) -> str:
        """Normalize extracted text for compact tool output."""
        compact = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        while "\n\n\n" in compact:
            compact = compact.replace("\n\n\n", "\n\n")
        return compact

    @staticmethod
    def _append_truncation_notice(text: str) -> str:
        """Append a compact truncation note when extracted content was capped."""
        notice = "*Content truncated for compact extraction.*"
        return f"{text}\n\n{notice}" if text else notice

    @classmethod
    def _format_links(cls, raw_links: list[dict[str, Any]]) -> list[str]:
        """Format extracted links into a compact markdown list."""
        lines: list[str] = []
        for item in raw_links[: cls._MAX_LINKS]:
            href = str(item.get("href", "")).strip()
            if not href:
                continue
            text = str(item.get("text", "")).strip() or href
            lines.append(f"- [{text}]({href})")
        return lines

    @classmethod
    def _format_result(
        cls,
        *,
        url: str,
        final_url: str,
        status_code: int | None,
        title: str,
        selector: str,
        goal: str,
        content: str,
        links: list[str],
    ) -> str:
        """Render extracted browser output as compact markdown."""
        lines = [
            "# Browser Extraction",
            "",
            "- Result type: success",
            f"- Requested URL: {url}",
            f"- Final URL: {final_url}",
            f"- Page title: {title or '(untitled)'}",
            f"- Extracted selector: {selector}",
            f"- HTTP status: {status_code if status_code is not None else 'N/A'}",
        ]
        if goal.strip():
            lines.append(f"- Goal: {goal.strip()}")

        lines.extend(["", "## Content", "", content])
        if links:
            lines.extend(["", "## Links", ""])
            lines.extend(links)
        return "\n".join(lines)

    @classmethod
    async def _route_request(cls, route: Any) -> None:
        """Abort blocked or non-essential requests to keep extraction safe and fast."""
        request_url = route.request.url
        method = (route.request.method or "GET").upper()
        if method not in cls._ALLOWED_HTTP_METHODS:
            cls._log_event(
                "browser_request_blocked",
                tool="browser",
                request_url=request_url,
                resource_type=route.request.resource_type,
                method=method,
                reason="HTTP method not allowed",
            )
            await route.abort("blockedbyclient")
            return
        try:
            await cls._validate_url(request_url)
        except (ValueError, BrowserNetworkError, BrowserAdmissionError) as exc:
            cls._log_event(
                "browser_request_blocked",
                tool="browser",
                request_url=request_url,
                resource_type=route.request.resource_type,
                method=method,
                reason=str(exc),
            )
            await route.abort("blockedbyclient")
            return
        if route.request.resource_type in cls._BLOCKED_RESOURCE_TYPES:
            await route.abort()
            return
        await route.continue_()

    @classmethod
    async def _wait_for_selector(
        cls,
        *,
        page: Any,
        selector: str,
        timeout_ms: int,
    ) -> None:
        """Wait briefly for a requested selector and fail with guidance if absent."""
        try:
            await page.wait_for_selector(selector, timeout=timeout_ms)
        except Exception as exc:
            raise await cls._selector_not_found_error(
                page=page,
                parameter_name="wait_for_selector",
                selector=selector,
            ) from exc

    @classmethod
    async def _ensure_selector_present(
        cls,
        *,
        page: Any,
        selector: str,
    ) -> None:
        """Verify an explicit extraction selector exists before evaluating it."""
        try:
            if await page.locator(selector).count():
                return
        except Exception as exc:
            raise await cls._selector_not_found_error(
                page=page,
                parameter_name="extract_selector",
                selector=selector,
            ) from exc
        raise await cls._selector_not_found_error(
            page=page,
            parameter_name="extract_selector",
            selector=selector,
        )

    @classmethod
    async def _candidate_root_selectors(cls, page: Any) -> list[str]:
        """Return simple candidate root selectors present on the page."""
        candidates: list[str] = []
        for selector in cls._ROOT_SELECTORS:
            if await page.locator(selector).count():
                candidates.append(selector)
        return candidates or ["body"]

    @classmethod
    async def _selector_not_found_error(
        cls,
        *,
        page: Any,
        parameter_name: str,
        selector: str,
    ) -> RuntimeError:
        """Build a consistent selector guidance error for missing selectors."""
        candidates = await cls._candidate_root_selectors(page)
        candidate_text = ", ".join(candidates) if candidates else "body"
        return RuntimeError(
            "result_type: selector_not_found\n"
            f"Requested {parameter_name} '{selector}' was not found. "
            f"Retry without selectors or use one of: {candidate_text}."
        )

    @staticmethod
    def _describe_element_selector(
        tag_name: str, element_id: str, class_name: str
    ) -> str:
        """Build a human-readable selector label for logging and output."""
        if element_id:
            return f"{tag_name}#{element_id}"
        classes = [item for item in class_name.split() if item]
        if classes:
            return f"{tag_name}.{'.'.join(classes[:3])}"
        return tag_name

    @classmethod
    def _validate_wait_until(cls, wait_until: str) -> str:
        """Validate the requested Playwright navigation readiness state."""
        normalized = (wait_until or "").strip().lower() or "domcontentloaded"
        if normalized not in cls._VALID_WAIT_UNTIL:
            allowed = ", ".join(sorted(cls._VALID_WAIT_UNTIL))
            raise ValueError(
                f"result_type: invalid_request\nwait_until must be one of: {allowed}"
            )
        return normalized

    @staticmethod
    async def _validate_url(url: str) -> None:
        """Reject non-web schemes and local/private network targets."""
        normalized = (url or "").strip()
        parsed = urlsplit(normalized)
        if parsed.scheme == "data":
            return
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(
                "result_type: blocked\nOnly http, https, and data URLs are supported"
            )
        try:
            await get_runtime_context().browser.validate_target(normalized)
        except WebUrlPolicyError as exc:
            raise ValueError(f"result_type: blocked\n{exc}") from exc

    @staticmethod
    def _format_error(message: str) -> str:
        """Render browser failures with a compact machine-readable result type."""
        if message.startswith("result_type:"):
            return f"Browser error\n{message}"
        return f"Browser error\nresult_type: error\n{message}"

    @staticmethod
    def _extract_result_type(message: str) -> str:
        """Parse a `result_type:` prefix from an error message for structured logs."""
        first_line = (message or "").split("\n", 1)[0].strip()
        if first_line.startswith("result_type:"):
            return first_line.split(":", 1)[1].strip() or "error"
        return "error"

    @classmethod
    def get_recovery_policy(cls) -> ToolRecoveryPolicy:
        return ToolRecoveryPolicy.MANUAL_REQUIRED
