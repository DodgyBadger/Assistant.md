"""Only confirmed usable browser state can support help after a read deadline."""

from __future__ import annotations

import asyncio
import json

import pytest
from playwright.async_api import CDPSession
from pydantic_ai.messages import ToolReturn

from validation.support.application import Application
from validation.support.browser.actions import element, view
from validation.support.browser.retained_site import browser_turn, retained_browser_site

pytestmark = pytest.mark.scenario


async def configure(app: Application, navigation_timeout: str = "1") -> None:
    await app.start()
    for key, value in (
        ("browser_min_memory_headroom_mb", "0"),
        ("browser_navigation_timeout_seconds", navigation_timeout),
    ):
        saved = app.request(
            f"/api/system/settings/general/{key}", "PUT", {"value": value}
        )
        assert saved.status_code == 200


async def test_committed_page_read_deadline_retains_same_page_for_help(
    app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = app.vault("BrowserRecoverableDeadlineVault")
    await configure(app, "1")
    with retained_browser_site(app, monkeypatch) as site:
        site.pages["/blocked-ready"] = (
            b'<main>Human step</main><label>Name<input name="name"></label><script src="/slow-script"></script>'
        )
        site.cookie_paths.add("/blocked-ready")
        try:
            deadline = await browser_turn(
                app, vault.name, "deadline-owner", url=site.url("/blocked-ready")
            )
            assert (
                site.script_requested.is_set()
            ), "Real external script loading must explain the readiness deadline"
            assert isinstance(deadline, ToolReturn)
            assert deadline.metadata.get("reason") == "read_deadline"
            assert (
                deadline.metadata["help_eligible"] is True
                and deadline.metadata["page_retained"] is True
            )
            assert "observation_ref" not in deadline.metadata
            current = await browser_turn(app, vault.name, "deadline-owner")
            assert isinstance(current, str)
            observed = json.loads(current)
            assert observed["browser_id"] == deadline.metadata["browser_id"]
            assert observed["page_id"] == deadline.metadata["page_id"]
            assert observed["url"] == site.url("/blocked-ready")
            assert "Human step" in observed["text"]
            authenticated = await browser_turn(
                app, vault.name, "deadline-owner", url=site.url("/state")
            )
            assert isinstance(authenticated, str)
            assert json.loads(authenticated)["text"] == "Signed in"
            assert json.loads(authenticated)["browser_id"] == observed["browser_id"]
            occupied = await browser_turn(
                app, vault.name, "deadline-other", url=site.url("/state")
            )
            assert (
                isinstance(occupied, ToolReturn)
                and occupied.metadata["reason"] == "capacity_limit"
            )
            records = [
                json.loads(line)
                for line in (app.root / "system" / "activity.log")
                .read_text()
                .splitlines()
            ]
            events = [
                record["data"]
                for record in records
                if record.get("data", {}).get("event") == "browser_read_deadline"
            ]
            assert any(
                event["session_id"] == "deadline-owner"
                and event["browser_id"] == observed["browser_id"]
                and event["task_id"]
                and event["help_eligible"]
                for event in events
            )
        finally:
            site.release_script.set()
            await browser_turn(app, vault.name, "deadline-owner", operation="close")


async def test_uncommitted_navigation_does_not_offer_help_for_requested_site(
    app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = app.vault("BrowserUncommittedDeadlineVault")
    await configure(app)
    with retained_browser_site(app, monkeypatch) as site:
        try:
            before = None
            before = await browser_turn(
                app, vault.name, "uncommitted", url=site.url("/prime")
            )
            assert isinstance(before, str)
            deadline = await browser_turn(
                app, vault.name, "uncommitted", url=site.url("/slow")
            )
            assert (
                isinstance(deadline, ToolReturn)
                and deadline.metadata.get("reason") == "read_deadline"
            )
            assert deadline.metadata["help_eligible"] is False
            assert deadline.metadata["page_retained"] is True
            assert deadline.metadata["retained_url"] == site.url("/prime")
            current = await browser_turn(app, vault.name, "uncommitted")
            assert (
                isinstance(current, str)
                and json.loads(current)["browser_id"]
                == json.loads(before)["browser_id"]
            )
        finally:
            site.release_slow.set()
            await browser_turn(app, vault.name, "uncommitted", operation="close")


@pytest.mark.parametrize("failed_inspection", [False, True])
async def test_delayed_post_requires_fresh_inspection_without_duplicate_submission(
    app: Application, monkeypatch: pytest.MonkeyPatch, failed_inspection: bool
) -> None:
    vault = app.vault("BrowserUncertainInspectionVault")
    await configure(app)
    with retained_browser_site(app, monkeypatch) as site:
        site.pages["/form"] = (
            b'<form method="post" action="/submit"><input name="name" value="initial"><button>Commit</button></form>'
        )
        site.hold_submission = True
        try:
            first = await browser_turn(
                app, vault.name, "uncertain-inspection", url=site.url("/form")
            )
            assert isinstance(first, str)
            old = next(
                control["ref"]
                for control in json.loads(first)["elements"]
                if control["label"] == "Commit"
            )
            uncertain = await browser_turn(
                app,
                vault.name,
                "uncertain-inspection",
                operation="click",
                reference=old,
            )
            assert (
                isinstance(uncertain, ToolReturn)
                and uncertain.metadata["reason"] == "action_uncertain"
            )
            assert uncertain.metadata["completion_uncertain"] is True
            assert uncertain.metadata["requires_inspection"] is True
            assert uncertain.metadata["phase"] == "browser_action"
            assert "observation_ref" not in uncertain.metadata
            assert site.submissions == [{"name": "initial"}]
            rejected = await browser_turn(
                app,
                vault.name,
                "uncertain-inspection",
                operation="click",
                reference=old,
            )
            assert (
                isinstance(rejected, ToolReturn)
                and rejected.metadata["reason"] == "stale_reference"
            )
            if failed_inspection:
                failed = await browser_turn(
                    app, vault.name, "uncertain-inspection", url=site.url("/slow")
                )
                assert (
                    isinstance(failed, ToolReturn)
                    and failed.metadata["help_eligible"] is False
                )
                assert "observation_ref" not in failed.metadata
                again = await browser_turn(
                    app,
                    vault.name,
                    "uncertain-inspection",
                    operation="click",
                    reference=old,
                )
                assert (
                    isinstance(again, ToolReturn)
                    and again.metadata["reason"] == "stale_reference"
                )
                assert site.receipt_reads == 0 and len(site.submissions) == 1
                site.release_slow.set()
            site.release_submission.set()
            inspected = await browser_turn(
                app, vault.name, "uncertain-inspection", url=site.url("/receipt")
            )
            assert isinstance(inspected, str)
            assert "Recorded submissions: 1" in json.loads(inspected)["text"]
            assert site.receipt_reads == 1 and site.submissions == [{"name": "initial"}]
        finally:
            site.release_submission.set()
            site.release_slow.set()
            await browser_turn(
                app, vault.name, "uncertain-inspection", operation="close"
            )


async def test_action_navigation_deadline_reports_the_retained_context(
    app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = app.vault("BrowserNavigationDiagnosticsVault")
    await configure(app)
    with retained_browser_site(app, monkeypatch) as site:
        site.pages["/form"] = (
            b'<form method="post" action="/submit"><button>Commit</button></form>'
        )
        site.submission_body = b'<main>Saved</main><script src="/slow-script"></script>'
        session_id = "action-navigation-diagnostics"
        original = view(
            await browser_turn(app, vault.name, session_id, url=site.url("/form"))
        )
        try:
            result = await browser_turn(
                app,
                vault.name,
                session_id,
                operation="click",
                reference=element(original, "Commit"),
            )
            assert isinstance(result, ToolReturn)
            assert result.metadata["reason"] == "action_uncertain"
            assert site.script_requested.is_set()
            started = app.events.select("browser_action_started")[0]["data"]
            failure = app.events.select("browser_action_failed")[0]["data"]
            assert failure["action_id"] == started["action_id"]
            assert failure["phase"] == "navigation"
            assert failure["dispatch"] == "acknowledged"
            assert failure["main_frame_navigation_seen"] is True
            assert failure["main_document_http_status"] == 200
            assert failure["context_retirement_requested"] is False
            assert not app.events.select("browser_context_closed")
            current = view(await browser_turn(app, vault.name, session_id))
            assert current["browser_id"] == original["browser_id"]
            assert current["page_id"] == original["page_id"]
            assert len(site.submissions) == 1
        finally:
            site.release_script.set()
            await browser_turn(app, vault.name, session_id, operation="close")


@pytest.mark.parametrize(
    ("navigation_method", "outcome"),
    [
        ("form", "loaded"),
        ("script_submit", "loaded"),
        ("location", "loaded"),
        ("location", "deadline"),
        ("location", "cancelled"),
    ],
)
async def test_slow_navigation_preserves_the_authenticated_context(
    app: Application,
    monkeypatch: pytest.MonkeyPatch,
    navigation_method: str,
    outcome: str,
) -> None:
    vault = app.vault("BrowserSlowNavigationVault")
    await configure(app, "1" if outcome == "deadline" else "5")
    with retained_browser_site(app, monkeypatch) as site:
        forms = {
            "form": b'<form method="post" action="/submit"><button>Continue</button></form>',
            "script_submit": (
                b'<form method="post" action="/submit"></form>'
                b'<a href="/submit" onclick="event.preventDefault();document.forms[0].submit()">Continue</a>'
            ),
            "location": b'<a href="/slow" onclick="event.preventDefault();window.location.href=this.href">Continue</a>',
        }
        site.pages["/form"] = forms[navigation_method]
        site.content_types["/slow"] = "text/html"
        site.cookie_paths.add("/form")
        site.hold_submission = True
        session_id = "slow-acknowledged-navigation"
        original = view(
            await browser_turn(app, vault.name, session_id, url=site.url("/form"))
        )

        async def release_slow_response() -> None:
            if navigation_method == "location":
                assert await asyncio.to_thread(site.slow_started.wait, 5)
            else:
                async with asyncio.timeout(5):
                    while not site.submissions:
                        await asyncio.sleep(0.02)
            # The server withholds the real document beyond the one-second
            # object release deadline while staying inside the navigation budget.
            if outcome == "cancelled":
                await asyncio.sleep(0.1)
                click.cancel()
            await asyncio.sleep(1.5)
            site.release_submission.set()
            site.release_slow.set()

        try:
            async with asyncio.TaskGroup() as tasks:
                click = tasks.create_task(
                    browser_turn(
                        app,
                        vault.name,
                        session_id,
                        operation="click",
                        reference=element(original, "Continue"),
                    )
                )
                tasks.create_task(release_slow_response())
            if navigation_method == "location":
                assert site.resource_requests == ["/slow"]
                destination = "/slow"
            else:
                assert len(site.submissions) == 1
                destination = "/submit"
            if outcome == "loaded":
                current = view(click.result())
                assert current["url"] == site.url(destination)
            else:
                if outcome == "cancelled":
                    assert click.cancelled()
                else:
                    result = click.result()
                    assert isinstance(result, ToolReturn)
                    assert result.metadata["reason"] == "action_uncertain"
                current = view(await browser_turn(app, vault.name, session_id))
            assert current["browser_id"] == original["browser_id"]
            assert current["page_id"] == original["page_id"]
            signed_in = view(
                await browser_turn(app, vault.name, session_id, url=site.url("/state"))
            )
            assert signed_in["browser_id"] == original["browser_id"]
            assert signed_in["page_id"] == original["page_id"]
            assert signed_in["text"] == "Signed in"
        finally:
            site.release_submission.set()
            site.release_slow.set()
            await browser_turn(app, vault.name, session_id, operation="close")


async def test_acknowledged_action_preserves_the_authenticated_context(
    app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = app.vault("BrowserAcknowledgedActionVault")
    await configure(app, "5")
    with retained_browser_site(app, monkeypatch) as site:
        site.pages["/form"] = (
            b'<form method="post" action="/submit"><button>Continue</button></form>'
        )
        site.cookie_paths.add("/form")
        session_id = "acknowledged-navigation"
        original = view(
            await browser_turn(app, vault.name, session_id, url=site.url("/form"))
        )
        send = CDPSession.send

        async def send_with_late_disposal(connection, method, params=None):
            # Delay only the old observer's disposal at the Chromium boundary.
            # The click, network request and other CDP calls use real Chromium.
            if method == "Runtime.callFunctionOn" and "this.dispose()" in (
                params or {}
            ).get("functionDeclaration", ""):
                await asyncio.sleep(1.2)
            return await send(connection, method, params)

        with monkeypatch.context() as protocol:
            protocol.setattr(CDPSession, "send", send_with_late_disposal)
            clicked = await browser_turn(
                app,
                vault.name,
                session_id,
                operation="click",
                reference=element(original, "Continue"),
            )
        assert len(site.submissions) == 1
        signed_in = view(
            await browser_turn(app, vault.name, session_id, url=site.url("/state"))
        )
        assert signed_in["browser_id"] == original["browser_id"]
        assert signed_in["page_id"] == original["page_id"]
        assert signed_in["text"] == "Signed in"
        assert view(clicked)["browser_id"] == original["browser_id"]


async def test_action_cleanup_deadline_identifies_command_and_retirement(
    app: Application, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = app.vault("BrowserActionDiagnosticsVault")
    await configure(app, "5")
    private_marker = "synthetic-action-diagnostics-private-3051"
    app.evidence.register_secret(private_marker)
    with retained_browser_site(app, monkeypatch) as site:
        site.pages["/form"] = (
            b'<form method="post" action="/submit"><input name="name" value="'
            + private_marker.encode()
            + b'"><button>Commit</button></form>'
        )
        session_id = "action-cleanup-diagnostics"
        first = view(
            await browser_turn(app, vault.name, session_id, url=site.url("/form"))
        )
        complete = view(
            await browser_turn(
                app,
                vault.name,
                session_id,
                operation="click",
                reference=element(first, "Commit"),
            )
        )
        assert complete["browser_id"] == first["browser_id"]
        second = view(
            await browser_turn(app, vault.name, session_id, url=site.url("/form"))
        )
        send = CDPSession.send

        async def send_with_late_release(connection, method, params=None):
            # Delay delivery of a real Chromium reply across the cleanup deadline.
            response = await send(connection, method, params)
            if method == "Runtime.releaseObjectGroup":
                await asyncio.sleep(1.2)
            return response

        with monkeypatch.context() as protocol:
            protocol.setattr(CDPSession, "send", send_with_late_release)
            failed = await browser_turn(
                app,
                vault.name,
                session_id,
                operation="click",
                reference=element(second, "Commit"),
            )
        assert isinstance(failed, ToolReturn)
        assert failed.metadata["completion_uncertain"] is True
        assert site.submissions == [{"name": private_marker}] * 2
        missing = await browser_turn(app, vault.name, session_id)
        assert isinstance(missing, ToolReturn)
        assert missing.metadata["reason"] == "no_current_page"

        records = [
            json.loads(line).get("data", {})
            for line in (app.root / "system" / "activity.log").read_text().splitlines()
        ]
        starts = [
            row for row in records if row.get("event") == "browser_action_started"
        ]
        completed = next(
            row for row in records if row.get("event") == "browser_action_completed"
        )
        failure = next(
            row for row in records if row.get("event") == "browser_action_failed"
        )
        closed = next(
            row for row in records if row.get("event") == "browser_context_closed"
        )
        assert completed["action_id"] == starts[0]["action_id"]
        assert completed["main_frame_navigation_seen"] is True
        assert completed["main_document_http_status"] == 200
        assert failure["action_id"] == closed["action_id"] == starts[1]["action_id"]
        assert failure["action_id"] != completed["action_id"]
        assert failure["phase"] == "observation_cleanup"
        assert failure["failed_command"] == "Runtime.releaseObjectGroup"
        assert failure["error_type"] == "TimeoutError"
        assert failure["dispatch"] == "acknowledged"
        assert failure["context_retirement_requested"] is True
        assert failure["browser_connected"] is True
        assert failure["page_crashed"] is False
        assert failure["elapsed_ms"] >= 1000
        assert private_marker not in json.dumps(records)
