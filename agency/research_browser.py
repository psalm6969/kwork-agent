"""Read-only browser over verified public documents. Network access stays in PublicResearch."""
import json
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlencode, urlsplit

from playwright.async_api import Error, async_playwright

from .privacy import has_credentials
from .research import ResearchError


def search_url(url, form, text):
    if (form["method"] != "get" or not form["name"] or not text.strip()
            or len(text)>300 or has_credentials(text) or "@" in text):
        raise ResearchError("Only a public GET search field is supported")
    base = urlsplit(url)
    dest = urlsplit(urljoin(url,form["action"]))
    if (dest.scheme,dest.netloc) != (base.scheme,base.netloc):
        raise ResearchError("Search must stay on the current origin")
    return dest._replace(query=urlencode({form["name"]:text}),fragment="").geturl()


class Browser:
    def __init__(self, box):
        self.box = box
        self.driver = self.browser = self.page = None
        self.url = None

    async def close(self):
        try:
            if self.browser:
                await self.browser.close()
        finally:
            if self.driver:
                await self.driver.stop()

    async def navigate(self, url):
        await self.box.invoke("page", {"url":url, "quote":"", "offset":0})
        raw, _ = self.box.archive.body(url)
        self.box.guard()
        if not self.browser:
            self.driver = await async_playwright().start()
            options = {"channel":"chromium"}
            if not Path(self.driver.chromium.executable_path).is_file():
                from .yandex_transport import BROWSER
                options = {"executable_path":str(BROWSER)}
            self.browser = await self.driver.chromium.launch(
                headless=True, chromium_sandbox=True, timeout=20000, **options,
                args=["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND",
                      "--proxy-server=http://127.0.0.1:1","--proxy-bypass-list=<-loopback>",
                      "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
        if self.page:
            await self.page.context.close()
        self.url = None
        context = await self.browser.new_context(offline=True, java_script_enabled=False,
                                                 service_workers="block", accept_downloads=False)
        context.set_default_timeout(3000)
        self.page = await context.new_page()

        async def serve(route):
            request = route.request
            if request.url == "https://snapshot.invalid/" and request.method == "GET" and request.is_navigation_request():
                await route.fulfill(body=raw, content_type="text/html", headers={
                    "Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"})
            else:
                await route.abort()

        await context.route("**/*", serve)
        await self.page.goto("https://snapshot.invalid/", wait_until="domcontentloaded")
        self.url = url

    async def inspect(self, action, target):
        try:
            if action == "open":
                await self.navigate(target)
                target = "body"
            elif not self.url:
                raise ResearchError("Open a public document first")
            elif action == "screenshot":
                return [await self.page.screenshot(timeout=5000)]
            elif action == "search":
                field = self.page.locator('input[type="search"]:visible')
                if await field.count() != 1:
                    raise ResearchError("Expected one visible public search field")
                form = await field.evaluate("""e => ({
                    name:e.name, method:e.form?.method, action:e.form?.getAttribute('action') || ''
                })""")
                await self.navigate(search_url(self.url,form,target))
                target = "body"
            elif action == "click":
                element = self.page.locator(target)
                if not await element.is_visible():
                    raise ResearchError("Element is not visible")
                tag = await element.evaluate("e => e.localName")
                if tag == "a" and (href := await element.get_attribute("href")):
                    url = urldefrag(urljoin(self.url,href)).url
                    if url != self.url:
                        await self.navigate(url)
                elif tag == "summary":
                    await element.click()
                else:
                    raise ResearchError("Only links and disclosure controls are available")
                target = "body"
            elif action != "dom":
                raise ResearchError("Unknown browser action")
            node = self.page.locator(target or "body").first
            return json.dumps({"url":self.url, "text":(await node.inner_text())[:1500],
                               "dom":await node.evaluate("e => e.outerHTML.slice(0,2000)")},ensure_ascii=False)
        except Error as exc:
            raise ResearchError("Browser: "+type(exc).__name__) from None
