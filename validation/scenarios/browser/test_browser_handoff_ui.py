"""Human sign-in through the real chat browser modal with private evidence."""

import asyncio
import json
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from playwright.async_api import expect

from validation.support.browser.browser_fullstack import hold_delivery, setting
from validation.support.browser.browser_sessions import load_thread, thread
from validation.support.browser.handoff_provider import browser_handoff_provider
from validation.support.browser.private_page import private_browser_page
from validation.support.browser.retained_site import retained_browser_site
from validation.support.browser.reverse_proxy import proxied_browser_application
from validation.support.chat.chat_persistence import PERSISTENCE_CONTEXT

pytestmark = pytest.mark.scenario


async def return_after_passive_frame(page, app, modal, handback, frame_url, status):
    async with hold_delivery(page, app, frame_url, first_only=True) as gate:
        await asyncio.wait_for(gate.held.wait(), 5)
        sent_after_capture = []

        def observe(request):
            if "/browser-handoff/" in request.url and request.url.endswith("/return"):
                sent_after_capture.append(gate.release.is_set())

        page.on("request", observe)
        try:
            async with page.expect_request(
                lambda r: "/browser-handoff/" in r.url
                and r.url.endswith("/return")
                and r.method == "POST"
            ) as returned:
                await expect(handback).to_be_enabled(timeout=1500)
                await handback.click()
                await expect(handback).to_be_disabled()
                await expect(
                    modal.get_by_label("Browser keyboard input")
                ).to_have_js_property("readOnly", True)
                assert sent_after_capture == []
                gate.release.set()
            response = await (await returned.value).response()
            if status == 409:
                assert response is not None and response.status == 409
                assert (await response.json())["detail"] == "credentials_pending"
            else:
                # The authoritative returned event can close the viewer and
                # cancel HTTP delivery. Require server acceptance for this exact
                # generation, not a response to a disposed presentation surface.
                if response is not None:
                    assert response.status == status
                state_path = urlsplit(frame_url).path.rsplit("/", 2)[0]
                accepted = await app.request_async(state_path)
                assert accepted.status_code == 200
                assert accepted.json()["status"] == "returned"
                assert accepted.json()["handoff_id"] == frame_url.split("/")[-2]
            assert sent_after_capture == [
                True
            ], "Handback overlapped capture or was repeated"
        finally:
            page.remove_listener("request", observe)


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    # Use the installed full Chromium bundle, as production does. The optional
    # separate headless-shell distribution is not installed in this container.
    return {**browser_type_launch_args, "channel": "chromium", "chromium_sandbox": True}


@pytest_asyncio.fixture
async def handoff_browser_app(browser_app, request):
    if request.param == "proxy":
        async with proxied_browser_application(browser_app) as application:
            yield application
    else:
        yield browser_app


@pytest.mark.parametrize(
    ("handoff_browser_app", "finish"),
    [
        ("direct", "return"),
        ("direct", "revise"),
        ("proxy", "return"),
        ("direct", "stop"),
        ("direct", "end"),
        ("proxy", "end_lost_response"),
    ],
    indirect=["handoff_browser_app"],
)
async def test_desktop_handoff_can_close_reopen_sign_in_and_resume_same_chat_task(
    handoff_browser_app, browser, monkeypatch, finish
):
    browser_app = handoff_browser_app
    app = browser_app.app
    app.write(
        browser_app.vault, "AssistantMD/Authoring/full_history.md", PERSISTENCE_CONTEXT
    )
    setting(app, "browser_min_memory_headroom_mb", "0")
    setting(app, "compaction_type", "none")
    sentinel = "synthetic-ui-private-password-62941"
    app.evidence.register_secret(sentinel)
    with retained_browser_site(app, monkeypatch) as site:
        site.sign_in_on_submit = True
        site.pages["/login"] = (
            b'<style>body{margin:0}input{position:absolute;left:20px;top:20px;width:200px;height:40px}</style><form method="post" action="/submit"><input type="password" name="password"></form><input type="checkbox" style="left:300px;top:20px;width:24px;height:24px" onclick="fetch(&quot;/mutation-applied&quot;)">'
        )
        with browser_handoff_provider(app, site) as calls:
            setting(app, "default_model", "code-tool-model")
            async with private_browser_page(
                browser_app, browser, forbidden=(sentinel,)
            ) as page:
                returns = []
                page.on(
                    "request",
                    lambda request: (
                        returns.append(True)
                        if "/browser-handoff/" in request.url
                        and request.url.endswith("/return")
                        else None
                    ),
                )
                if finish in {"return", "revise"}:
                    await page.set_viewport_size({"width": 900, "height": 620})
                if finish == "end_lost_response":
                    # This chat exists before the UI fetches its session list.
                    thread(
                        browser_app,
                        "pending-end-other-chat",
                        [("Browser help", "Awaiting human help")],
                    )
                await page.goto(browser_app.url)
                await page.locator("#vault-selector").select_option(
                    browser_app.vault.name
                )
                await page.locator("#chat-input").fill(
                    "Open the controlled website, request human sign-in, then report completion."
                )
                await page.get_by_role(
                    "button", name="Send message", exact=True
                ).click()
                link = page.get_by_role("button", name="Open browser", exact=True)
                await expect(link).to_be_visible(timeout=20000)
                handoff_notice = page.locator("#chat-messages").get_by_role("status")
                await expect(handoff_notice).not_to_be_empty()
                waiting_notice = await handoff_notice.inner_text()
                async with page.expect_response(
                    lambda r: r.url.endswith("/claim")
                ) as claimed:
                    await link.click()
                claim_response = await claimed.value
                assert claim_response.status == 200
                claimed_view = await claim_response.json()
                session_id = claim_response.url.split("/sessions/", 1)[1].split("/", 1)[
                    0
                ]
                modal = page.get_by_role("dialog", name="Browser", exact=True)
                await expect(modal).to_be_visible()
                preview = modal.get_by_role("img", name="Browser page", exact=True)
                await expect(preview).to_be_visible()
                site_url = urlsplit(site.url("/login"))
                await expect(modal.get_by_label("Website origin")).to_have_text(
                    f"{site_url.scheme}://{site_url.netloc}"
                )
                handback = modal.get_by_role(
                    "button", name="Return control", exact=True
                )
                await expect(handback).to_be_enabled()
                frame_url = (
                    browser_app.url
                    + f"/api/chat/sessions/{session_id}/browser-handoff/{claimed_view['handoff_id']}/frame"
                )
                blob_url = await preview.get_attribute("src")
                if finish not in {"return", "revise"}:
                    if finish == "end_lost_response":
                        close_url = frame_url.removesuffix("/frame") + "/close"
                        async with hold_delivery(
                            page,
                            app,
                            close_url,
                            method="POST",
                            first_only=True,
                            abort_on_release=True,
                        ) as gate:
                            await modal.get_by_role(
                                "button", name="End session", exact=True
                            ).click()
                            await asyncio.wait_for(gate.held.wait(), 5)
                            assert gate.requests[0]["status"] == 200
                            await expect(modal).to_have_count(0)
                            task = await app.wait_task(claimed_view["task_id"])
                            assert task["status"] == "cancelled"
                            await expect(
                                page.get_by_role(
                                    "button",
                                    name="Stop the active response",
                                    exact=True,
                                )
                            ).not_to_be_visible()
                            # Another stopped browser is a separate owned chat;
                            # switching to it must not expose a silently ignored End.
                            from core.runtime.state import get_runtime_context
                            from validation.support.browser.handoff import (
                                waiting_handoff,
                            )
                            from validation.support.browser.retained_site import (
                                browser_turn,
                            )

                            other = "pending-end-other-chat"
                            await browser_turn(
                                app,
                                browser_app.vault.name,
                                other,
                                url=site.url("/login"),
                            )
                            waiting = asyncio.create_task(
                                browser_turn(
                                    app,
                                    browser_app.vault.name,
                                    other,
                                    operation="handoff",
                                )
                            )
                            other_view = await waiting_handoff(app, waiting, other)
                            await get_runtime_context().task_coordinator.cancel_task(
                                other_view["task_id"]
                            )
                            with pytest.raises(asyncio.CancelledError):
                                await waiting
                            await load_thread(page, browser_app, other)
                            other_end = page.get_by_role(
                                "button", name="End browser session", exact=True
                            )
                            await expect(other_end).to_be_visible()
                            await expect(other_end).to_be_disabled()
                            gate.release.set()
                        await expect(other_end).to_be_enabled()
                        async with page.expect_response(
                            lambda r: r.url.endswith("/close") and other in r.url
                        ) as ended_other:
                            await other_end.click()
                        assert (await ended_other.value).status == 200
                        await load_thread(page, browser_app, session_id)
                        recovery = page.get_by_role(
                            "group", name="Browser session", exact=True
                        )
                        await expect(recovery.get_by_role("alert")).to_be_visible()
                        assert len(calls) == 2 and site.submissions == []
                        assert len(returns) == 0
                        assert (
                            await app.request_async(
                                f"/api/chat/sessions/{session_id}/browser-handoff"
                            )
                        ).status_code == 404
                        return
                    if finish == "end":
                        # Ending must discard even populated private credentials.
                        bounds = await preview.bounding_box()
                        assert bounds is not None
                        await preview.click(
                            position={
                                "x": 50 * bounds["width"] / 1280,
                                "y": 40 * bounds["height"] / 800,
                            }
                        )
                        await page.keyboard.type(sentinel)
                        await expect(handback).to_be_enabled()
                        async with hold_delivery(
                            page, app, frame_url, first_only=True
                        ) as gate:
                            await asyncio.wait_for(gate.held.wait(), 5)
                            async with page.expect_response(
                                lambda r: "/browser-handoff/" in r.url
                                and r.url.endswith("/close")
                            ) as ended:
                                await modal.get_by_role(
                                    "button", name="End session", exact=True
                                ).click()
                                await expect(modal).to_have_count(0)
                                gate.release.set()
                            assert (await ended.value).status == 200
                        task = await app.wait_task(claimed_view["task_id"])
                        assert task["status"] == "cancelled"
                        assert len(calls) == 2 and site.submissions == []
                        assert len(returns) == 0
                        assert (
                            await app.request_async(
                                f"/api/chat/sessions/{session_id}/browser-handoff"
                            )
                        ).status_code == 404
                        return
                    if finish == "stop":
                        async with hold_delivery(
                            page, app, frame_url, first_only=True
                        ) as gate:
                            await asyncio.wait_for(gate.held.wait(), 5)
                            await expect(handback).to_be_enabled()
                            await handback.click()
                            await page.locator("#chat-messages").evaluate(
                                "element => { const wrapper = document.createElement('div'); wrapper.append(...element.children); element.append(wrapper); wrapper.remove(); }"
                            )
                            await expect(modal).to_have_count(0)
                            gate.release.set()
                    else:
                        await modal.get_by_role(
                            "button", name="Close", exact=True
                        ).click()
                    await expect(modal).to_have_count(0)
                    assert not await page.evaluate(
                        "async url => { try { await fetch(url); return true; } catch { return false; } }",
                        blob_url,
                    )
                    assert len(calls) == 2 and site.submissions == []
                    assert len(returns) == 0
                    if finish == "stop":
                        await page.get_by_role(
                            "button", name="Stop the active response", exact=True
                        ).click()
                        task = await app.wait_task(claimed_view["task_id"])
                        assert task["status"] == "cancelled"
                        await expect(
                            page.get_by_role("button", name="Open browser", exact=True)
                        ).to_have_count(0)
                        await expect(modal).to_have_count(0)
                        assert len(calls) == 2 and site.submissions == []
                        assert len(returns) == 0
                        # History must recover the stopped browser independently
                        # of the now-terminal task's transient message artifacts.
                        await page.reload()
                        await page.locator("#vault-selector").select_option(
                            browser_app.vault.name
                        )
                        await page.get_by_role(
                            "button", name="Open chat settings", exact=True
                        ).click()
                        await page.locator(
                            f'[data-session-browser-row-id="{session_id}"]'
                        ).click()
                        end_session = page.get_by_role(
                            "button", name="End browser session", exact=True
                        )
                        await expect(end_session).to_be_visible()
                        async with page.expect_response(
                            lambda r: "/browser-handoff/" in r.url
                            and r.url.endswith("/close")
                        ) as ended:
                            await end_session.click()
                        assert (await ended.value).status == 200
                        assert len(calls) == 2 and site.submissions == []
                        assert (
                            await app.request_async(
                                f"/api/chat/sessions/{session_id}/browser-handoff"
                            )
                        ).status_code == 404
                        return
                bounds = await preview.bounding_box()
                assert bounds is not None
                await preview.click(
                    position={
                        "x": 310 * bounds["width"] / 1280,
                        "y": 30 * bounds["height"] / 800,
                    }
                )
                assert await asyncio.to_thread(site.mutation_applied.wait, 5)
                await expect(
                    modal.get_by_label("Browser keyboard input")
                ).not_to_be_focused()
                preview_controls = modal.get_by_role(
                    "group", name="Browser page controls", exact=True
                )
                await expect(preview_controls).to_be_focused()
                # Passive pixel replacement must not take keyboard focus away
                # from the preview while the user decides what to type next.
                for _ in range(2):
                    async with page.expect_response(
                        lambda r: "/browser-handoff/" in r.url
                        and r.url.endswith("/frame")
                    ):
                        pass
                await expect(preview_controls).to_be_focused()
                if finish in {"return", "revise"}:
                    # Native scrolling over app chrome must not become a wheel
                    # event inside the remote website or reset on frame refresh.
                    await modal.get_by_role("heading").hover()
                    await page.mouse.wheel(0, 1000)
                    await page.wait_for_function(
                        "() => document.querySelector('dialog[aria-label=Browser]').scrollTop > 0"
                    )
                    before = await modal.evaluate("element => element.scrollTop")
                    for _ in range(2):
                        async with page.expect_response(
                            lambda r: "/browser-handoff/" in r.url
                            and r.url.endswith("/frame")
                        ) as captured:
                            pass
                        await (await captured.value).finished()
                    await expect(preview).to_be_visible()
                    after = await modal.evaluate("element => element.scrollTop")
                    assert (
                        after >= before - 1
                    ), "Passive frame refresh reset modal scrolling"
                    await expect(handback).to_be_in_viewport(ratio=1)
                bounds = await preview.bounding_box()
                assert bounds is not None
                # Hold only delivery of a real passive frame. A user's click
                # on the still-displayed page must not disappear during polling.
                async with hold_delivery(
                    page,
                    app,
                    browser_app.url
                    + f"/api/chat/sessions/{session_id}/browser-handoff/{claimed_view['handoff_id']}/frame",
                    first_only=True,
                ) as gate:
                    await asyncio.wait_for(gate.held.wait(), 5)
                    await preview.click(
                        position={
                            "x": 50 * bounds["width"] / 1280,
                            "y": 40 * bounds["height"] / 800,
                        }
                    )
                    await page.keyboard.type(sentinel)
                    gate.release.set()
                await expect(handback).to_be_enabled()
                frame_url = (
                    browser_app.url
                    + f"/api/chat/sessions/{session_id}/browser-handoff/{claimed_view['handoff_id']}/frame"
                )
                await return_after_passive_frame(
                    page, app, modal, handback, frame_url, 409
                )
                await expect(modal).to_be_visible()
                local_state = await page.evaluate(
                    "JSON.stringify([localStorage, sessionStorage])"
                )
                private_stored = sentinel in local_state
                assert not private_stored, "Private input reached browser storage"
                blob_url = await preview.get_attribute("src")
                await modal.get_by_role("button", name="Close", exact=True).click()
                await expect(modal).to_have_count(0)
                assert not await page.evaluate(
                    "async url => { try { await fetch(url); return true; } catch { return false; } }",
                    blob_url,
                )
                assert len(calls) == 2 and site.submissions == []
                assert len(returns) == 1
                # Reload while human control is held: replay restores the link,
                # then delay reattachment until the user has reopened the viewer.
                await page.reload()
                await page.locator("#vault-selector").select_option(
                    browser_app.vault.name
                )
                modal = page.get_by_role("dialog", name="Browser", exact=True)
                handback = modal.get_by_role(
                    "button", name="Return control", exact=True
                )
                task_url = f"{browser_app.url}/api/chat/tasks/{claimed_view['task_id']}"
                async with hold_delivery(
                    page, app, f"{task_url}/replay-snapshot", first_only=True
                ) as replay:
                    await load_thread(page, browser_app, session_id)
                    await asyncio.wait_for(replay.held.wait(), 10)
                    await expect(link).to_be_enabled()
                    await link.click()
                    await expect(handback).to_be_enabled()
                    async with page.expect_request(f"{task_url}/events*"):
                        replay.release.set()
                await expect(modal).to_be_visible()
                await expect(handback).to_be_enabled()
                await modal.get_by_label("Browser keyboard input").press("Enter")
                async with asyncio.timeout(10):
                    while not site.submissions:
                        await asyncio.sleep(0.05)
                await expect(handback).to_be_enabled()
                replacement_id = None
                if finish == "revise":
                    updated_prompt = "Keep this login and inspect the current page; cancel the previous plan."
                    await modal.get_by_role(
                        "button", name="More return options", exact=True
                    ).click()
                    await modal.get_by_role(
                        "menuitem", name="Return with instructions", exact=True
                    ).click()
                    await modal.get_by_role(
                        "textbox", name="Updated instructions", exact=True
                    ).fill(updated_prompt)
                    async with page.expect_response(
                        lambda r: r.url.endswith("/return-with-instructions")
                    ) as revised:
                        await modal.get_by_role(
                            "button", name="Return with instructions", exact=True
                        ).click()
                    accepted = await revised.value
                    assert accepted.status == 200
                    replacement_id = (await accepted.json())["task"]["task_id"]
                    assert replacement_id != claimed_view["task_id"]
                    await expect(
                        page.locator("#chat-messages").get_by_text(
                            updated_prompt, exact=True
                        )
                    ).to_be_visible(timeout=20000)
                else:
                    await return_after_passive_frame(
                        page, app, modal, handback, frame_url, 200
                    )
                await expect(modal).to_have_count(0)
                if finish != "revise":
                    await expect(link).to_be_hidden()
                    # A changed acknowledgement must not depend on fixed copy.
                    handoff_notice = page.locator("#chat-messages").get_by_role(
                        "status"
                    )
                    await expect(handoff_notice).not_to_be_empty()
                    await expect(handoff_notice).not_to_have_text(waiting_notice)
                await expect(
                    page.locator("#chat-messages").get_by_text(
                        "Human handoff completed.", exact=True
                    )
                ).to_be_visible(timeout=20000)
                assert site.submissions == [{"password": sentinel}]
                assert len(calls) == 4
                assert len(returns) == (1 if finish == "revise" else 2)
                from core.runtime.state import get_runtime_context

                runtime = get_runtime_context()
                task = await app.wait_task(claimed_view["task_id"])
                assert task["status"] == (
                    "cancelled" if finish == "revise" else "completed"
                )
                if replacement_id:
                    assert (await app.wait_task(replacement_id))[
                        "status"
                    ] == "completed"
                    assert updated_prompt in json.dumps(calls[2]["messages"])
                # Provider/history audit is in memory, before evidence redaction.
                private_leaked = (
                    sentinel in json.dumps(calls)
                    or sentinel
                    in repr(
                        runtime.chat_store.get_stored_messages(
                            session_id, browser_app.vault.name
                        )
                    )
                    or sentinel
                    in repr(
                        runtime.chat_store.get_tool_events(
                            session_id, browser_app.vault.name
                        )
                    )
                )
                assert not private_leaked
                await page.reload()
                await page.locator("#vault-selector").select_option(
                    browser_app.vault.name
                )
                await page.get_by_role(
                    "button", name="Open chat settings", exact=True
                ).click()
                await page.locator("[data-session-browser-row-id]").first.click()
                await expect(
                    page.locator("#chat-messages").get_by_text(
                        "Human handoff completed.", exact=True
                    )
                ).to_be_visible()
                await expect(
                    page.get_by_role("button", name="Open browser", exact=True)
                ).to_have_count(0)


async def test_sign_in_window_uses_same_modal_and_restores_original_chat_browser(
    browser_app, browser, monkeypatch
):
    app = browser_app.app
    setting(app, "browser_min_memory_headroom_mb", "0")
    setting(app, "compaction_type", "none")
    sentinel = "synthetic-ui-popup-password-83015"
    app.evidence.register_secret(sentinel)
    with retained_browser_site(app, monkeypatch) as site:
        site.sign_in_on_submit = True
        site.pages["/login"] = (
            b"""<style>body{margin:0}button{position:absolute;left:20px;top:20px;width:180px;height:40px}</style><button onclick="window.open('/popup-login','sign-in')">Sign in</button>"""
        )
        site.pages["/popup-login"] = (
            "<style>body{margin:0}input{position:absolute;left:20px;top:20px;width:200px;height:40px}</style>"
            '<form method="post" action="/submit"><input type="password" name="password" '
            "onfocus=\"fetch('/resources-finished')\" "
            f"oninput=\"if(this.value.length==={len(sentinel)}) fetch('/mutation-applied')\"></form>"
        ).encode()
        site.submission_body = (
            b'<script>opener.location.href="/after";window.close()</script>'
        )
        with browser_handoff_provider(app, site) as calls:
            setting(app, "default_model", "code-tool-model")
            async with private_browser_page(
                browser_app, browser, forbidden=(sentinel,)
            ) as page:
                await page.goto(browser_app.url)
                await page.locator("#vault-selector").select_option(
                    browser_app.vault.name
                )
                await page.locator("#chat-input").fill(
                    "Open the controlled website, request human sign-in, then report completion."
                )
                await page.get_by_role(
                    "button", name="Send message", exact=True
                ).click()
                await page.get_by_role("button", name="Open browser", exact=True).click(
                    timeout=20000
                )
                modal = page.get_by_role("dialog", name="Browser", exact=True)
                handback = modal.get_by_role(
                    "button", name="Return control", exact=True
                )

                async def click_page():
                    await expect(handback).to_be_enabled()
                    preview = modal.get_by_role("img", name="Browser page", exact=True)
                    bounds = await preview.bounding_box()
                    assert bounds is not None
                    await preview.click(
                        position={
                            "x": 50 * bounds["width"] / 1280,
                            "y": 40 * bounds["height"] / 800,
                        }
                    )

                await click_page()
                original = modal.get_by_role("button", name="Original page", exact=True)
                sign_in = modal.get_by_role("button", name="Sign-in window", exact=True)
                await expect(original).to_be_enabled(timeout=10000)
                await expect(sign_in).to_be_disabled()
                assert (
                    len(page.context.pages) == 1
                ), "Authentication stays inside the existing app modal"
                await click_page()
                assert await asyncio.to_thread(
                    site.resource_load_complete.wait, 10
                ), "Click must focus the retained sign-in field"
                await modal.get_by_label("Browser keyboard input").fill(sentinel)
                assert await asyncio.to_thread(
                    site.mutation_applied.wait, 10
                ), "Credential input must reach the sign-in field before switching pages"
                await expect(handback).to_be_enabled()
                await original.click()
                await expect(sign_in).to_be_enabled()
                async with page.expect_request(
                    lambda request: request.method == "POST"
                    and request.url.endswith("/return")
                ) as refused:
                    await handback.click()
                refusal = await (await refused.value).response()
                assert refusal is not None and refusal.status == 409
                assert (await refusal.json())["detail"] == "credentials_pending"
                assert len(calls) == 2
                await expect(modal).to_be_visible()
                await sign_in.click()
                await expect(original).to_be_enabled()
                await expect(handback).to_be_enabled()
                await modal.get_by_label("Browser keyboard input").press("Enter")
                await expect(original).to_be_hidden(timeout=10000)
                await expect(sign_in).to_be_hidden()
                await expect(handback).to_be_enabled()
                assert site.submissions == [{"password": sentinel}]
                await handback.click()
                await expect(modal).to_have_count(0)
                await expect(
                    page.locator("#chat-messages").get_by_text(
                        "Human handoff completed.", exact=True
                    )
                ).to_be_visible(timeout=20000)
                assert len(calls) == 4
                leaked = sentinel in json.dumps(
                    calls
                ) or sentinel in await page.evaluate(
                    "JSON.stringify([localStorage, sessionStorage])"
                )
                assert not leaked


async def test_ordinary_chat_history_loads_without_any_browser_handoff(
    browser_app, browser
):
    thread(browser_app, "ordinary-chat", [("Question", "Retained ordinary answer")])
    async with private_browser_page(browser_app, browser) as page:
        await load_thread(page, browser_app, "ordinary-chat")
        await expect(
            page.locator("#chat-messages").get_by_text(
                "Retained ordinary answer", exact=True
            )
        ).to_be_visible()
        await expect(
            page.get_by_role(
                "button", name="Fork session from this message", exact=True
            )
        ).to_have_count(1)
        await page.reload()
        await load_thread(page, browser_app, "ordinary-chat")
        await expect(
            page.get_by_role(
                "button", name="Fork session from this message", exact=True
            )
        ).to_have_count(1)
