"""Deny external test traffic before collection and throughout Playwright execution."""
from ipaddress import ip_address
from pathlib import Path
import os
import socket
import tempfile
from urllib.parse import urlsplit


DENIED = "Local regression network is disabled"
_BROWSER_FLAGS = (
    "--proxy-server=http://127.0.0.1:1",
    "--proxy-bypass-list=<-loopback>",
    "--host-resolver-rules=MAP * ~NOTFOUND",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-extensions",
    "--disable-quic",
    "--dns-prefetch-disable",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
)


def loopback(host):
    if isinstance(host, bytes):
        host = host.decode("ascii")
    if host in {"localhost", "localhost."}:
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def blocked(*_args, **_kwargs):
    raise AssertionError(DENIED)


async def async_blocked(*args, **kwargs):
    blocked(*args, **kwargs)


def _sockets():
    lookup = socket.getaddrinfo

    def local_lookup(host, *args, **kwargs):
        if host is not None and not loopback(host):
            blocked()
        result = lookup(host, *args, **kwargs)
        if host is not None and any(not loopback(row[-1][0]) for row in result if row[0] in (socket.AF_INET, socket.AF_INET6)):
            blocked()
        return result

    def restrict(method):
        def call(sock, *args, **kwargs):
            address = args[-1] if args else kwargs.get("address")
            if sock.family in (socket.AF_INET, socket.AF_INET6) and not loopback(address[0]):
                blocked()
            return method(sock, *args, **kwargs)
        return call

    socket.getaddrinfo = local_lookup
    socket.gethostbyname = lambda host: local_lookup(host, None, socket.AF_INET)[0][-1][0]
    host_info = socket.gethostbyname_ex

    def local_host_info(host):
        local_lookup(host, None, socket.AF_INET)
        result = host_info(host)
        if any(not loopback(address) for address in result[2]):
            blocked()
        return result

    socket.gethostbyname_ex = local_host_info
    reverse = socket.gethostbyaddr

    def local_reverse(host):
        if not loopback(host):
            blocked()
        return reverse(host)

    socket.gethostbyaddr = local_reverse
    for name in ("connect", "connect_ex", "sendto"):
        setattr(socket.socket, name, restrict(getattr(socket.socket, name)))


def _browser_options(browser_type, options):
    if browser_type.name != "chromium" or any(options.get(key) for key in (
        "executable_path", "channel", "ignore_default_args", "proxy", "args"
    )):
        blocked()
    if options.get("chromium_sandbox") is True:
        options["channel"] = "chromium"  # bundled full Chromium, still offline
    return {**options, "args": list(_BROWSER_FLAGS)}


def _isolated_profile(user_data_dir, roots):
    if not user_data_dir:
        return  # Playwright generates an ephemeral profile.
    directory = Path(user_data_dir).resolve()
    local_app = Path(os.environ.get("LOCALAPPDATA", Path.home())).resolve()
    forbidden = (local_app / "Kwork-AI-Agency", local_app / "Google" / "Chrome" / "User Data",
                 local_app / "Microsoft" / "Edge" / "User Data")
    if any(directory.is_relative_to(root) for root in forbidden) or not any(
        directory != root and directory.is_relative_to(root) for root in roots
    ):
        raise AssertionError("Persistent test profiles must be isolated in pytest temporary directories")


def _default_route(route):
    if urlsplit(route.request.url).scheme in {"http", "https", "ws", "wss"}:
        route.abort("blockedbyclient")
    else:
        route.fallback()


async def _async_default_route(route):
    if urlsplit(route.request.url).scheme in {"http", "https", "ws", "wss"}:
        await route.abort("blockedbyclient")
    else:
        await route.fallback()


def _sync_browser(roots):
    from playwright.sync_api import APIRequest, APIRequestContext, Browser, BrowserType, Route, WebSocketRoute

    launch, persistent = BrowserType.launch, BrowserType.launch_persistent_context
    create_context, create_page = Browser.new_context, Browser.new_page

    def isolate_context(context):
        context.route("**/*", _default_route)
        context.route_web_socket("**/*", lambda route: route.close())
        return context

    def launch_chromium(self, **options):
        return launch(self, **_browser_options(self, options))

    def open_profile(self, user_data_dir=None, **options):
        _isolated_profile(user_data_dir, roots)
        context = persistent(self, user_data_dir, **{**_browser_options(self, options), "service_workers": "block"})
        return isolate_context(context)

    def new_context(self, **options):
        context = create_context(self, **{**options, "service_workers": "block"})
        return isolate_context(context)

    def new_page(self, **options):
        page = create_page(self, **{**options, "service_workers": "block"})
        isolate_context(page.context)
        return page

    BrowserType.launch = launch_chromium
    BrowserType.launch_persistent_context = open_profile
    BrowserType.connect = BrowserType.connect_over_cdp = APIRequest.new_context = blocked
    Browser.new_context, Browser.new_page = new_context, new_page
    Route.continue_ = lambda self, **_: self.abort("blockedbyclient")
    Route.fetch = blocked
    WebSocketRoute.connect_to_server = blocked
    for method in ("fetch", "get", "post", "put", "patch", "delete", "head"):
        setattr(APIRequestContext, method, blocked)


def _async_browser(roots):
    from playwright.async_api import APIRequest, APIRequestContext, Browser, BrowserType, Route, WebSocketRoute

    launch, persistent = BrowserType.launch, BrowserType.launch_persistent_context
    create_context, create_page = Browser.new_context, Browser.new_page

    async def close_web_socket(route):
        await route.close()

    async def isolate_context(context):
        await context.route("**/*", _async_default_route)
        await context.route_web_socket("**/*", close_web_socket)
        return context

    async def launch_chromium(self, **options):
        return await launch(self, **_browser_options(self, options))

    async def open_profile(self, user_data_dir=None, **options):
        _isolated_profile(user_data_dir, roots)
        context = await persistent(self, user_data_dir, **{**_browser_options(self, options), "service_workers": "block"})
        return await isolate_context(context)

    async def new_context(self, **options):
        context = await create_context(self, **{**options, "service_workers": "block"})
        return await isolate_context(context)

    async def new_page(self, **options):
        page = await create_page(self, **{**options, "service_workers": "block"})
        await isolate_context(page.context)
        return page

    async def stop_route(self, **_):
        await self.abort("blockedbyclient")

    BrowserType.launch = launch_chromium
    BrowserType.launch_persistent_context = open_profile
    BrowserType.connect = BrowserType.connect_over_cdp = APIRequest.new_context = async_blocked
    Browser.new_context, Browser.new_page = new_context, new_page
    Route.continue_, Route.fetch = stop_route, async_blocked
    WebSocketRoute.connect_to_server = blocked
    for method in ("fetch", "get", "post", "put", "patch", "delete", "head"):
        setattr(APIRequestContext, method, async_blocked)


_installed = False


def install(base_temp=None):
    global _installed
    if _installed:
        return
    roots = [Path(tempfile.gettempdir()).resolve()]
    if base_temp:
        path = Path(base_temp).resolve()
        work = Path(__file__).resolve().parent
        if not path.is_relative_to(roots[0]) and (path.parent != work or not path.name.startswith(("test-", "audit-v2-"))):
            raise AssertionError("Use pytest temporary storage or a new work/test-* directory")
        roots.append(path)
    _sockets()
    # The dedicated Windows downloader has its own interpreter and socket module.
    from agency.research import PublicResearch, ResearchError
    def offline_fetcher(*args, **kwargs):
        raise ResearchError("Offline test: Research network disabled")
    PublicResearch._external = offline_fetcher
    from agency import yandex_transport
    yandex_transport.read = offline_fetcher
    _sync_browser(roots)
    _async_browser(roots)
    _installed = True
