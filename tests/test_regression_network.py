"""Independent proof that regression tests cannot reach the live browser transport."""
import asyncio
from pathlib import Path
import socket

import pytest

from agency.kwork import Kwork
from agency.platform import MarketplaceRef, PlatformError


@pytest.mark.parametrize("connect", ["connect", "connect_ex", "sendto"])
def test_external_python_io_denied(connect):
    kind = socket.SOCK_DGRAM if connect == "sendto" else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, kind) as sock:
        args = (b"probe", ("192.0.2.1", 443)) if connect == "sendto" else (("192.0.2.1", 443),)
        with pytest.raises(AssertionError, match="network is disabled"):
            getattr(sock, connect)(*args)
    with pytest.raises(AssertionError, match="network is disabled"):
        socket.getaddrinfo("kwork.ru", 443)


def test_permissive_callback_cannot_start_saved_profile_or_reach_live_orders(tmp_path, monkeypatch):
    from playwright.sync_api import Error, sync_playwright

    target = MarketplaceRef("17", "/track?id=17", "Fixture")
    with sync_playwright() as browser:
        chromium = Path(browser.chromium.executable_path)
        if not chromium.is_file():
            pytest.skip("Playwright Chromium is not installed")
    local_app = tmp_path / "local"
    working_profile = local_app / "Kwork-AI-Agency" / "playwright-chromium"
    working_profile.mkdir(parents=True)
    with monkeypatch.context() as env:
        env.setenv("LOCALAPPDATA", str(local_app))
        env.setenv("PLAYWRIGHT_BROWSERS_PATH", str(chromium.parents[2]))
        with pytest.raises(AssertionError, match="profiles must be isolated"):
            Kwork(working_profile, browser="chromium", permit=lambda _: True)._detail_exchange(target, "order")
    with sync_playwright() as browser:
        context = browser.chromium.launch_persistent_context(tmp_path / "browser", headless=False)
        try:
            page = context.pages[0]
            with pytest.raises(Error, match="ERR_BLOCKED_BY_CLIENT"):
                page.goto("https://kwork.ru/track?id=17")
            # An overly broad test handler may fulfill a fixture, but cannot pass traffic onward.
            context.route("**/*", lambda route: route.continue_())
            with pytest.raises(Error, match="ERR_BLOCKED_BY_CLIENT"):
                page.goto("https://kwork.ru/projects")
            with pytest.raises(AssertionError, match="network is disabled"):
                context.request.get("https://kwork.ru/projects")
            context.route("**/fixture", lambda route: route.fulfill(body="isolated fixture"))
            fixture = context.new_page()
            assert fixture.goto("https://kwork.ru/fixture").text() == "isolated fixture"
            assert fixture.evaluate("""() => new Promise(resolve => {
                const ws = new WebSocket('wss://kwork.ru/test');
                ws.onopen = () => resolve('opened');
                ws.onclose = () => resolve('closed');
                setTimeout(() => resolve('timed out'), 3000);
            })""") == "closed"
        finally:
            context.close()
    # The archived failure was a permissive callback and no registered fixture.
    with pytest.raises(PlatformError, match="navigation_failed_or_timed_out"):
        asyncio.run(Kwork(tmp_path, browser="chromium", permit=lambda _: True).read_order(target))
