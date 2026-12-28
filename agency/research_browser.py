"""Disposable browser for public research. Every request is checked before network access."""
import asyncio
import base64
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qsl, urljoin, urlencode, urlsplit

from playwright.async_api import Error, async_playwright

from .privacy import has_credentials
from .research import ResearchError, USER_AGENT
from .yandex_transport import BROWSER, ZONES

# Endpoint policy belongs to the host, never to the model or the page.
PUBLIC_SEARCH = {
    "https://egrul.nalog.ru/": ("query", {"nameEq", "region", "page", "vyp3CaptchaToken",
                                         "PreventChromeAutocomplete"}),
    "https://pb.nalog.ru/search-proc.json": ("queryAll", {"mode","page","pageSize","pbCaptchaToken","token"}),
}
MAX_BODY = 8 << 20


def search_url(url, form, text):
    if (form["method"] != "get" or not form["name"] or not text.strip()
            or len(text)>300 or has_credentials(text) or "@" in text):
        raise ResearchError("Only a public GET search field is supported")
    base = urlsplit(url)
    dest = urlsplit(urljoin(url,form["action"]))
    if (dest.scheme,dest.netloc) != (base.scheme,base.netloc):
        raise ResearchError("Search must stay on the current origin")
    return dest._replace(query=urlencode({form["name"]:text}),fragment="").geturl()


def public_post(url, body, text, policy=PUBLIC_SEARCH):
    if url not in policy or not text or len(body)>2048:
        return False
    field, optional = policy[url]
    pairs = parse_qsl(body,keep_blank_values=True,strict_parsing=True,max_num_fields=12)
    values = dict(pairs)
    return (len(values)==len(pairs) and values.get(field)==text and
            set(values)<=optional | {field} and not any(v for k,v in values.items() if k.lower().endswith("token")) and
            values.get("mode","search-all")=="search-all" and
            not values.get("PreventChromeAutocomplete") and
            not any("@" in value or has_credentials(value) for value in values.values()))


class Browser:
    def __init__(self, box):
        self.box = box
        self.driver = self.browser = self.page = None
        self.host = self.url = self.filled = self.blocked = None
        self.pending = None
        self.denied = None
        self.documents = []
        self.count = self.size = 0
        self.network_error = None
        self.closing = False

    async def close(self):
        self.closing = True
        try:
            if self.browser:
                await self.browser.close()
        finally:
            if self.driver:
                await self.driver.stop()
            self.browser = self.driver = self.page = None

    async def navigate(self, url):
        self.box.guard()
        reader = self.box.reader
        if has_credentials(url):
            raise ResearchError("Credentials in source URL")
        host = urlsplit(url).hostname
        reader.hosts |= {host}
        await asyncio.to_thread(reader.check,url)
        await self.close()
        self.closing = False
        self.host, self.url = host, url
        self.filled = self.pending = self.blocked = None
        self.network_error = self.denied = None
        self.documents = []
        self.count = self.size = 0
        address = await asyncio.to_thread(reader._address,host)
        self.driver = await async_playwright().start()
        opts = {"channel":"chromium"}
        if host.endswith(ZONES) or not Path(self.driver.chromium.executable_path).is_file():
            opts = {"executable_path":str(BROWSER)}
        self.browser = await self.driver.chromium.launch(
            headless=True, chromium_sandbox=True, timeout=20000, **opts,
            args=["--no-proxy-server","--disable-background-networking","--disable-quic",
                  "--disable-extensions","--disable-component-update","--dns-prefetch-disable",
                  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                  f"--host-resolver-rules=MAP {host} {address}, MAP * ~NOTFOUND"])
        context = await self.browser.new_context(service_workers="block",accept_downloads=False,
                                                 user_agent=USER_AGENT,java_script_enabled=True)
        context.set_default_timeout(7000)
        self.page = await context.new_page()
        await context.route_web_socket("**/*",lambda ws:ws.close())
        # Keep a single request interceptor on the active tab. Reject popups before navigation.
        await context.route("**/*",self.reject_popups)
        self.cdp = await context.new_cdp_session(self.page)
        self.frame = (await self.cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
        await self.cdp.send("Network.enable",{"maxTotalBufferSize":16<<20,"maxResourceBufferSize":MAX_BODY})
        await self.cdp.send("Fetch.enable",{"patterns":[{"urlPattern":"*","requestStage":"Request"}]})
        self.cdp.on("Fetch.requestPaused",self.intercept)
        self.cdp.on("Network.loadingFailed",self.failed)
        await self.page.goto(url,wait_until="domcontentloaded",timeout=90000)

    async def reject_popups(self, route):
        if route.request.frame.page != self.page:
            await route.abort()
        else:
            await route.continue_()

    async def intercept(self, event):
        try:
            await self.handle_request(event)
        except Error:
            if not self.closing:
                self.blocked = "Browser interception failed"

    async def handle_request(self, event):
        if "responseStatusCode" in event or "responseErrorReason" in event:
            return await self.response(event)
        req = event["request"]
        params = {"requestId":event["requestId"]}
        explicit = self.pending is not None
        try:
            self.box.guard()
            url = req["url"]
            parsed = self.box.reader._validate(url)
            if (event.get("frameId")!=self.frame or event.get("redirectedRequestId") or parsed.hostname!=self.host
                    or self.blocked or self.count>=100 or has_credentials(url)
                    or re.search(r"(?i)(?:^|/)(?:login|logout|auth|delete|remove|pay|order|send|register|sign-in|checkout)(?:[./-]|$)",parsed.path)):
                raise ResearchError("Request denied")
            if req["method"]=="POST":
                ticket, self.pending = self.pending, None
                headers = {k.lower():v for k,v in req["headers"].items()}
                if not ticket or time.monotonic()>ticket[0]:
                    raise ResearchError("No recent search click")
                if not headers.get("content-type","").startswith("application/x-www-form-urlencoded"):
                    raise ResearchError("Unsupported POST encoding")
                if not public_post(url,req.get("postData",""),ticket[1]):
                    raise ResearchError("POST requires a verified public search")
            elif req["method"]!="GET" or event["resourceType"] not in {"Document","Script","Stylesheet","Image","Font","XHR","Fetch"}:
                raise ResearchError("Unsupported request")
            self.box.reader.check(url)
            self.count += 1
            await asyncio.to_thread(self.box.reader.pace,self.host)
            self.box.guard()
            if self.closing:
                return
        except (ResearchError,Error,ValueError,KeyError,TypeError) as exc:
            if req["method"]=="POST" and explicit:
                self.denied = str(exc) if isinstance(exc,ResearchError) else "Invalid search request"
            await self.cdp.send("Fetch.failRequest",{**params,"errorReason":"BlockedByClient"})
            return
        await self.cdp.send("Fetch.continueRequest",{**params,"interceptResponse":True})

    def failed(self, event):
        if event.get("type") in {"XHR","Fetch","Document"}:
            reason = event.get("errorText","")
            if re.fullmatch(r"net::ERR_[A-Z_0-9]+",reason):
                self.network_error = reason

    async def response(self, event):
        params = {"requestId":event["requestId"]}
        try:
            self.box.guard()
            status = event.get("responseStatusCode",0)
            if not status and event.get("responseErrorReason"):
                self.network_error = event["responseErrorReason"]
                await self.cdp.send("Fetch.continueResponse",params)
                return
            headers = {item["name"].lower():item["value"] for item in event.get("responseHeaders",[])}
            length = int(headers.get("content-length","0"))
            if status in (401,403,429):
                self.blocked = f"Access restriction HTTP {status}"
            if (self.blocked or not 200<=status<300 or length>MAX_BODY or self.size+length>32<<20):
                raise ResearchError("Response denied")
            self.size += length
            mime = headers.get("content-type","").split(";")[0].lower()
            url = event["request"]["url"]
            if mime=="application/pdf" or event["resourceType"] in {"Document","XHR","Fetch"}:
                data = await self.cdp.send("Fetch.getResponseBody",params)
                raw = base64.b64decode(data["body"]) if data["base64Encoded"] else data["body"].encode()
                if len(raw)>MAX_BODY or self.size+len(raw)-length>32<<20:
                    raise ResearchError("Response too large")
                self.size += len(raw)-length
                if mime=="application/pdf":
                    if not raw.startswith(b"%PDF-"):
                        raise ResearchError("Invalid PDF")
                    await asyncio.to_thread(self.box.archive.save,url,raw)
                    self.documents.append(url)
                    await self.cdp.send("Fetch.fulfillRequest",{**params,"responseCode":200,
                        "responseHeaders":[{"name":"Content-Type","value":"text/plain"}],
                        "body":base64.b64encode(b"Public PDF archived. Read with page.").decode()})
                    return
                if b'"captchaRequired":true' in re.sub(rb'\s+',b'',raw) or b'"captchaSearch"' in raw:
                    self.blocked = "CAPTCHA required"
                    raise ResearchError(self.blocked)
                if event["request"]["method"]=="GET" and mime in {"text/html","application/json","text/plain"}:
                    self.box.archive.save(url,raw)
                    self.documents.append(url)
            await self.cdp.send("Fetch.continueResponse",params)
        except (Error,ResearchError,ValueError,TypeError,KeyError):
            try:
                await self.cdp.send("Fetch.failRequest",{**params,"errorReason":"BlockedByClient"})
            except Error:
                pass

    async def inspect(self, action, target, value=""):
        try:
            if self.denied and action!="open":
                raise ResearchError(self.denied)
            if action == "open":
                await self.navigate(target)
                target = "body"
            elif not self.page:
                raise ResearchError("Open a public document first")
            if self.blocked:
                raise ResearchError(self.blocked)
            if action == "screenshot":
                return [await self.page.screenshot(timeout=5000)]
            if action == "fill":
                if not value.strip() or len(value)>300 or has_credentials(value) or "@" in value:
                    raise ResearchError("Use public search text")
                field = self.page.locator(target)
                if not await field.evaluate("e => e.matches('input[type=search],input[type=text],input:not([type])')"):
                    raise ResearchError("Only visible public text fields")
                await field.fill(value)
                self.filled = value
            elif action == "select":
                await self.page.locator(target).select_option(label=value)
            elif action == "click":
                element = self.page.locator(target)
                if not await element.is_visible():
                    raise ResearchError("Element is not visible")
                if not await element.evaluate("e => e.matches('a[href],button,summary,input[type=submit],input[type=button],[role=button]')"):
                    raise ResearchError("Use a visible link, button or disclosure")
                self.pending = (time.monotonic()+2,self.filled)
                await element.click(timeout=12000)
            elif action == "wait":
                await self.page.locator(target).first.wait_for(state="visible",timeout=20000)
            elif action == "search":
                field = self.page.locator('input[type="search"]:visible')
                if await field.count()!=1:
                    raise ResearchError("Expected one visible public search field")
                form = await field.evaluate("""e => ({
                    name:e.name, method:e.form?.method, action:e.form?.getAttribute('action') || ''
                })""")
                await self.navigate(search_url(self.url,form,target))
            elif action not in {"open","dom"}:
                raise ResearchError("Unknown browser action")
            if self.blocked:
                raise ResearchError(self.blocked)
            if self.denied:
                raise ResearchError(self.denied)
            node = self.page.locator(target or "body").first if action=="dom" else self.page.locator("body")
            return json.dumps({"url":self.page.url,"text":(await node.inner_text())[:1800],
                               "dom":await node.evaluate("e => e.outerHTML.slice(0,2400)"),
                               "controls":await self.page.locator("input,select,button").evaluate_all(
                                   "es => es.filter(e=>e.getClientRects().length).slice(0,15).map(e=>[e.localName,e.id,e.type,e.innerText.slice(0,50)])"),
                               "documents":self.documents[-6:]},ensure_ascii=False)
        except Error as exc:
            raise ResearchError(self.blocked or self.denied or self.network_error or "Browser: "+type(exc).__name__) from None
