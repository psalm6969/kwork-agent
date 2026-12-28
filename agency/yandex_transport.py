"""Read one public document with a disposable Yandex Browser context."""
from pathlib import Path
from urllib.parse import urlsplit

from .research import ResearchError, USER_AGENT

BROWSER = Path(r"C:\Program Files\Yandex\YandexBrowser\Application\browser.exe")
ZONES = (".ru", ".su", ".xn--p1ai")


def read(url, address, limit):
    from playwright.sync_api import Error, sync_playwright

    if not BROWSER.is_file():
        raise ResearchError("Yandex Browser is unavailable")
    host = urlsplit(url).hostname
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(BROWSER), chromium_sandbox=True, headless=True, timeout=20000,
                args=["--no-proxy-server", "--disable-background-networking",
                      f"--host-resolver-rules=MAP {host} {address}"])
            closing = False
            try:
                context = browser.new_context(java_script_enabled=False, service_workers="block",
                                              accept_downloads=False, user_agent=USER_AGENT)
                page = context.new_page()
                cdp = context.new_cdp_session(page)
                cdp.send("Network.enable", {"maxTotalBufferSize":limit,"maxResourceBufferSize":limit})
                cdp.send("Fetch.enable", {"patterns":[{"urlPattern":"*","requestStage":"Request"},
                                                     {"urlPattern":"*","requestStage":"Response"}]})
                def intercept(event):
                    try:
                        handle_request(event)
                    except Error:
                        if not closing:
                            raise

                def handle_request(event):
                    request = event["request"]
                    params = {"requestId":event["requestId"]}
                    status = event.get("responseStatusCode")
                    if (request["url"]!=url or request["method"]!="GET" or event["resourceType"]!="Document"
                            or event.get("redirectedRequestId") or status and 300<=status<400):
                        cdp.send("Fetch.failRequest", {**params,"errorReason":"BlockedByClient"})
                    elif status:
                        headers = {h["name"].lower():h["value"] for h in event["responseHeaders"]}
                        length = headers.get("content-length","0")
                        if not length.isdecimal() or int(length)>limit:
                            cdp.send("Fetch.failRequest",{**params,"errorReason":"BlockedByClient"})
                        else:
                            cdp.send("Fetch.continueResponse",params)
                    else:
                        cdp.send("Fetch.continueRequest",params)
                cdp.on("Fetch.requestPaused",intercept)
                response = page.goto(url,wait_until="domcontentloaded",timeout=15000)
                if not response or response.url!=url or response.server_addr()["ipAddress"]!=address:
                    raise ResearchError("Unexpected browser destination")
                body = response.body()
                if len(body)>limit:
                    raise ResearchError("Browser response exceeds resource limit")
                return response.status,response.headers.get("content-type",""),body
            finally:
                closing = True
                browser.close()
    except (Error,ValueError,KeyError,TypeError,OSError) as exc:
        raise ResearchError(f"Yandex Browser: {str(exc).splitlines()[0][:150]}") from None
