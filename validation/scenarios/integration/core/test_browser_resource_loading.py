"""Real post-human navigation must retain the page's public CSS resources."""

import asyncio
import json
import socket
import time
from urllib.parse import urlsplit

import pytest

from validation.support.browser.human_transport import claimed_browser, fresh_frame
from validation.support.browser.retained_site import (
    PUBLIC_IP,
    browser_turn,
    retained_browser_site,
)

pytestmark = pytest.mark.scenario


async def test_disconnected_socks_client_cancels_pending_dial(app, monkeypatch):
    from core.runtime.state import get_runtime_context

    await app.start()
    proxy = urlsplit(await get_runtime_context().browser.proxy_url())
    connect = asyncio.open_connection
    dial_started, dial_cancelled = asyncio.Event(), asyncio.Event()

    async def hold_dial(host=None, port=None, **options):
        if host == PUBLIC_IP:
            dial_started.set()
            try:
                await asyncio.Future()
            finally:
                dial_cancelled.set()
        return await connect(host, port, **options)

    monkeypatch.setattr(asyncio, "open_connection", hold_dial)
    reader, writer = await connect(proxy.hostname, proxy.port)
    try:
        async with asyncio.timeout(3):
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            assert await reader.readexactly(2) == b"\x05\x00"
            writer.write(
                b"\x05\x01\x00\x01" + socket.inet_aton(PUBLIC_IP) + b"\x00\x50"
            )
            await writer.drain()
            await dial_started.wait()
    finally:
        writer.close()
        await writer.wait_closed()
    async with asyncio.timeout(2):
        await dial_cancelled.wait()


async def test_socks_half_close_preserves_pipelined_data(app, monkeypatch):
    from core.runtime.state import get_runtime_context

    await app.start()
    proxy = urlsplit(await get_runtime_context().browser.proxy_url())
    connect = asyncio.open_connection
    dial_started, release_dial = asyncio.Event(), asyncio.Event()

    async def echo(reader, writer):
        try:
            writer.write(await reader.read())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
    async with upstream:
        port = upstream.sockets[0].getsockname()[1]

        async def hold_dial(host=None, port=None, **options):
            if host == PUBLIC_IP:
                dial_started.set()
                await release_dial.wait()
                host = "127.0.0.1"
            return await connect(host, port, **options)

        monkeypatch.setattr(asyncio, "open_connection", hold_dial)
        reader, writer = await connect(proxy.hostname, proxy.port)
        try:
            async with asyncio.timeout(4):
                writer.write(b"\x05\x01\x00")
                await writer.drain()
                assert await reader.readexactly(2) == b"\x05\x00"
                writer.write(
                    b"\x05\x01\x00\x01"
                    + socket.inet_aton(PUBLIC_IP)
                    + port.to_bytes(2, "big")
                )
                await writer.drain()
                await dial_started.wait()
                writer.write(b"buffered")
                writer.write_eof()
                await writer.drain()
                await asyncio.sleep(0.05)
                release_dial.set()
                assert (await reader.readexactly(10))[:2] == b"\x05\x00"
                assert await reader.read() == b"buffered"
        finally:
            release_dial.set()
            writer.close()
            await writer.wait_closed()


async def test_slow_upstream_connection_uses_the_navigation_budget(app, monkeypatch):
    vault = app.vault("SlowBrowserConnectionVault")
    await app.start()
    for key, value in (
        ("browser_min_memory_headroom_mb", "0"),
        ("browser_navigation_timeout_seconds", "18"),
    ):
        assert (
            app.request(
                f"/api/system/settings/general/{key}", "PUT", {"value": value}
            ).status_code
            == 200
        )
    with retained_browser_site(app, monkeypatch) as site:
        connect = asyncio.open_connection
        entered = asyncio.Event()

        async def slow_upstream(host=None, port=None, **options):
            # Only the external dial is delayed. Socket pinning, the SOCKS
            # exchange, the Chromium navigation and real HTTP stay in the loop.
            if host == PUBLIC_IP and port == site.port:
                entered.set()
                await asyncio.sleep(10.5)
            return await connect(host, port, **options)

        with monkeypatch.context() as transport:
            transport.setattr(asyncio, "open_connection", slow_upstream)
            opened = await browser_turn(
                app, vault.name, "slow-upstream", url=site.url("/prime")
            )
        assert entered.is_set()
        assert isinstance(opened, str), getattr(opened, "metadata", None)
        signed_in = await browser_turn(
            app, vault.name, "slow-upstream", url=site.url("/state")
        )
        assert isinstance(signed_in, str)
        observation = json.loads(signed_in)
        assert observation["browser_id"] == json.loads(opened)["browser_id"]
        assert observation["text"] == "Signed in"


async def test_post_human_navigation_applies_a_burst_of_public_stylesheets(
    app, monkeypatch
):
    async with claimed_browser(app, monkeypatch, session_id="stylesheet-handoff") as (
        site,
        client,
        operation,
        path,
        _state,
    ):
        for index in range(8):
            resource = f"/theme-{index}.css"
            site.content_types[resource] = "text/css; charset=utf-8"
            site.pages[resource] = f":root{{--theme-{index}:applied}}".encode()
        hosts = [f"cdn-{i}.resource-tests.example" for i in range(8)]
        site.dns_hosts.update(hosts)
        links = "".join(
            f'<link rel="stylesheet" href="{("http://" + hosts[index] + ":" + str(site.port)) if index >= 2 else ""}/theme-{index}.css">'
            for index in range(8)
        )
        site.submission_body = (
            "<!doctype html><html><head>"
            + links
            + """</head><body><main>Loading styles</main><script>
            addEventListener('load', () => {
                const style = getComputedStyle(document.documentElement);
                const complete = Array.from({length:8}, (_, i) =>
                    style.getPropertyValue('--theme-' + i).trim() === 'applied').every(Boolean);
                document.querySelector('main').textContent = complete
                    ? 'All stylesheet resources applied' : 'Stylesheet resources missing';
                fetch('/resources-finished');
            });
            </script></body></html>"""
        ).encode()
        original_dns = socket.getaddrinfo

        def delayed_public_dns(host, port, *args, **kwargs):
            # Only this declared external site's DNS latency is substituted.
            # Actual route admission, proxy, IP pinning and HTTP/CSS stay real.
            if host in site.dns_hosts:
                time.sleep(0.15)
            return original_dns(host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", delayed_public_dns)
        metadata = await fresh_frame(client, path)
        response = await client.post(
            path + "/input", json={**metadata, "kind": "click", "x": 70, "y": 100}
        )
        assert response.status_code == 200
        assert await asyncio.to_thread(site.resource_load_complete.wait, 8)
        await fresh_frame(client, path)
        assert (await client.post(path + "/return")).status_code == 200
        assert isinstance(await operation, str)
        snapshot = await browser_turn(
            app, app.vault("BrowserTransportBoundaryVault").name, "stylesheet-handoff"
        )
        assert isinstance(snapshot, str)
        assert "All stylesheet resources applied" in json.loads(snapshot)["text"]
        assert sorted(site.resource_requests) == [
            f"/theme-{index}.css" for index in range(8)
        ]


async def test_shared_dns_validates_each_url_and_does_not_cache_or_cancel_other_callers(
    app, monkeypatch
):
    from threading import Event, Timer

    from pydantic_ai.messages import ToolReturn

    from core.browser.network import BrowserResolver
    from core.runtime.execution_tasks import chat_session_scope
    from core.runtime.state import get_runtime_context
    from core.web.errors import WebUrlPolicyError

    vault = app.vault("BrowserSharedDNSVault")
    await app.start()
    assert (
        app.request(
            "/api/system/settings/general/browser_min_memory_headroom_mb",
            "PUT",
            {"value": "0"},
        ).status_code
        == 200
    )
    entered, release = Event(), Event()
    original_dns = socket.getaddrinfo
    addresses = ["93.184.215.14"]
    queries = []

    def controlled_dns(host, port, *args, **kwargs):
        if host != "shared-styles.example":
            return original_dns(host, port, *args, **kwargs)
        queries.append(host)
        entered.set()
        assert release.wait(10), "External DNS release was not supplied"
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (addresses[0], port or 443))
        ]

    monkeypatch.setattr(socket, "getaddrinfo", controlled_dns)
    resolver = BrowserResolver()
    first = asyncio.create_task(resolver.resolve("https://shared-styles.example/a.css"))
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(
            resolver.resolve("https://shared-styles.example/b.css")
        )
        await asyncio.sleep(
            0
        )  # Admit the second real caller before cancelling the first.
        for invalid in (
            "ftp://shared-styles.example/a.css",
            "https://user:synthetic-css-secret@shared-styles.example/a.css",
        ):
            with pytest.raises(WebUrlPolicyError):
                await resolver.resolve(invalid)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        release.set()
        assert (await second)[1] == ("93.184.215.14",)
        assert len(queries) == 1
        # A subsequent private answer must be rejected: shared work is not a
        # lasting DNS approval or permission to reach a private destination.
        addresses[0] = "127.0.0.1"
        with pytest.raises(WebUrlPolicyError):
            await resolver.resolve("https://shared-styles.example/c.css")
        assert len(queries) == 2
        # Ordinary extraction uses the runtime's same bounded resolver. The
        # separate timer only bounds the declared external DNS delay, so the
        # old synchronous path can fail responsiveness rather than hang pytest.
        entered.clear()
        release.clear()
        deadline = Timer(3, release.set)
        deadline.start()
        extraction = asyncio.create_task(
            browser_turn(
                app,
                vault.name,
                "extraction-dns",
                interactive=False,
                url="https://shared-styles.example/extraction",
            )
        )
        replacement = None
        try:
            started = asyncio.get_running_loop().time()
            assert await asyncio.to_thread(entered.wait, 2)
            assert (await app.request_async("/api/health")).status_code == 200
            assert (
                asyncio.get_running_loop().time() - started < 1
            ), "External extraction DNS blocked the application loop"
            assert not extraction.done()
            runtime = get_runtime_context()
            tasks = await runtime.task_coordinator.list_tasks(
                scope=chat_session_scope("extraction-dns"), include_terminal=False
            )
            assert len(tasks) == 1
            await runtime.task_coordinator.cancel_task(tasks[0].task_id)
            done, _ = await asyncio.wait({extraction}, timeout=1)
            assert extraction in done, "Stop waited for the external DNS worker"
            with pytest.raises(asyncio.CancelledError):
                await extraction
            task = await runtime.task_coordinator.get_task(tasks[0].task_id)
            assert task is not None and task.status == "cancelled"
            assert not release.is_set(), "The external DNS gate ended before Stop"
            replacement = asyncio.create_task(
                browser_turn(
                    app,
                    vault.name,
                    "replacement-extraction-dns",
                    interactive=False,
                    url="https://shared-styles.example/replacement-extraction",
                )
            )
            await asyncio.sleep(0.05)
            assert not replacement.done()
            assert len(queries) == 3, "Cancelled DNS work was dispatched again"
            release.set()
            result = await replacement
            assert (
                isinstance(result, ToolReturn) and result.metadata["status"] == "failed"
            )
            app.events.require(
                "browser_navigation_failed",
                url="https://shared-styles.example/replacement-extraction",
                result_type="blocked",
            )
        finally:
            release.set()
            deadline.cancel()
            deadline.join(timeout=1)
            extraction.cancel()
            if replacement is not None:
                replacement.cancel()
            await asyncio.gather(
                extraction,
                *([replacement] if replacement is not None else []),
                return_exceptions=True,
            )
    finally:
        release.set()
        first.cancel()
        if second is not None:
            second.cancel()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )
        await resolver.close()


async def test_shared_dns_bounds_actual_jobs_and_waiting_callers_after_cancellation(
    app, monkeypatch
):
    from threading import Event, Lock

    from core.browser.network import BrowserNetworkError, BrowserResolver

    await app.start()
    entered, release, guard = Event(), Event(), Lock()
    queries = []
    original_dns = socket.getaddrinfo

    def controlled_dns(host, port, *args, **kwargs):
        if not host.endswith(".resource-budget.example"):
            return original_dns(host, port, *args, **kwargs)
        with guard:
            queries.append(host)
            if len(queries) == 4:
                entered.set()
        assert release.wait(10), "External DNS release was not supplied"
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port or 443))
        ]

    monkeypatch.setattr(socket, "getaddrinfo", controlled_dns)
    resolver = BrowserResolver()
    owners = [
        asyncio.create_task(resolver.resolve(f"https://{i}.resource-budget.example/"))
        for i in range(32)
    ]
    callers = []
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        for task in owners:
            task.cancel()
        await asyncio.gather(*owners, return_exceptions=True)
        # Timing out a queued caller must leave its job owned as well.
        with pytest.raises(BrowserNetworkError, match="deadline"):
            await resolver.resolve("https://31.resource-budget.example/deadline")
        # Cancelled callers must not free running or queued job admissions.
        with pytest.raises(BrowserNetworkError):
            await resolver.resolve("https://overflow.resource-budget.example/")
        callers = [
            asyncio.create_task(
                resolver.resolve(f"https://0.resource-budget.example/{i}")
            )
            for i in range(32)
        ]
        await asyncio.sleep(0)  # Let the bounded set reach its real await points.
        with pytest.raises(BrowserNetworkError):
            await resolver.resolve("https://0.resource-budget.example/overflow")
        callers[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await callers[0]
        replacement = asyncio.create_task(
            resolver.resolve("https://0.resource-budget.example/replacement")
        )
        callers.append(replacement)
        await asyncio.sleep(0)
        assert not replacement.done(), "Cancellation did not release caller admission"
        assert len(queries) == 4
        # Shutdown must cancel all 28 queued lookups before they do external
        # work, while retaining the four real workers until they finish.
        closing = asyncio.create_task(resolver.close())
        await asyncio.sleep(0)
        assert not closing.done()
        assert len(queries) == 4
        release.set()
        values = await asyncio.gather(*callers[1:])
        await closing
        assert all(value[1] == ("93.184.215.14",) for value in values)
        assert len(queries) == 4
    finally:
        release.set()
        for task in owners + callers:
            task.cancel()
        await asyncio.gather(*owners, *callers, return_exceptions=True)
        if closing is not None:
            await closing
        else:
            await resolver.close()
