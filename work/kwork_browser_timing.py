"""Read-only timings for the selected browser and Kwork's public project lists."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import perf_counter
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agency.browser_profile import BROWSERS, browser_profile
from agency.main import single_worker
from stage0_kwork_read import StopRead, open_page, public_projects


def ms(mark):
    return round((perf_counter() - mark) * 1000, 1)


def emit(**record):
    print(json.dumps(record, ensure_ascii=False), flush=True)


def values(page):
    return page.evaluate("""() => {
        const n = performance.getEntriesByType('navigation')[0];
        if (!n) return {};
        const pick = k => Math.round(n[k]*10)/10;
        return {
            dns_ms: Math.round(Math.max(0, n.domainLookupEnd - n.domainLookupStart)*10)/10,
            connect_ms: Math.round(Math.max(0, n.connectEnd - n.connectStart)*10)/10,
            ttfb_ms: pick('responseStart'),
            headers_after_request_ms: Math.round(Math.max(0, n.responseStart - n.requestStart)*10)/10,
            response_end_ms: pick('responseEnd'),
            dom_event_ms: pick('domContentLoadedEventEnd'),
            load_event_ms: pick('loadEventEnd') || null,
            protocol: n.nextHopProtocol, transfer_bytes: n.transferSize,
            cached: n.deliveryType === 'cache'
        };
    }""")


def socket_route(response, executable, profile):
    if not response or os.name != "nt":
        return {"status": "unavailable"}
    try:
        peer = response.server_addr()
    except Error:
        return {"status": "unavailable"}
    if not peer:
        return {"status": "unavailable"}
    address = str(ipaddress.ip_address(peer["ipAddress"]))
    env = dict(os.environ, KWORK_TIMING_EXE=executable, KWORK_TIMING_PROFILE=str(profile),
               KWORK_TIMING_REMOTE=address, KWORK_TIMING_PORT=str(peer["port"]))
    command = """
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $processes = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" | Where-Object {
        $_.ExecutablePath -eq $env:KWORK_TIMING_EXE
    })
    $browserIds = @($processes | Where-Object {
        $_.CommandLine -match [regex]::Escape($env:KWORK_TIMING_PROFILE)
    } | Select-Object -ExpandProperty ProcessId)
    do {
        $children = @($processes | Where-Object {
            $_.ParentProcessId -in $browserIds -and $_.ProcessId -notin $browserIds
        } | Select-Object -ExpandProperty ProcessId)
        $browserIds += $children
    } while ($children.Count)
    $sockets = @(Get-NetTCPConnection -RemoteAddress $env:KWORK_TIMING_REMOTE -RemotePort ([int]$env:KWORK_TIMING_PORT) -State Established -ErrorAction SilentlyContinue |
        Where-Object { $_.OwningProcess -in $browserIds } | ForEach-Object {
            $name = (Get-NetIPAddress -IPAddress $_.LocalAddress -ErrorAction SilentlyContinue | Select-Object -First 1).InterfaceAlias
            [pscustomobject]@{pid=$_.OwningProcess; source=$_.LocalAddress; interface=$name}
        })
    ConvertTo-Json -InputObject $sockets -Compress
    """
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                capture_output=True, encoding="utf-8", env=env, timeout=12, check=True,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        sockets = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"status": "unavailable", "remote": address}
    return {"status": "observed" if sockets else "no_matching_tcp_socket", "remote": address,
            "remote_port": peer["port"], "connections": sockets}


def public_list(page, path, resources=False, route=None):
    session = page.context.new_cdp_session(page) if resources else None
    baseline = {}
    if session:
        session.send("Performance.enable")
        baseline = {item["name"]: item["value"] for item in session.send("Performance.getMetrics")["metrics"]}
    documents = []

    def record(response):
        if response.request.resource_type == "document" and urlsplit(response.url).hostname == "kwork.ru":
            documents.append(response)

    if route:
        page.on("response", record)
    started = perf_counter()
    try:
        open_page(page, path)
    finally:
        if route:
            page.remove_listener("response", record)
    dom = ms(started)
    waiting = perf_counter()
    selector = page.locator('a[href*="/projects/"]').first
    selector.wait_for(state="visible", timeout=12000)
    selector_ms = ms(waiting)
    parsing = perf_counter()
    projects = public_projects(page)
    parse_ms = ms(parsing)
    emit(step="project_list", path=path, navigation_ms=dom, card_wait_ms=selector_ms,
         card_extract_ms=parse_ms, total_to_cards_ms=ms(started), projects=len(projects), timing=values(page))
    if session:
        after = {item["name"]: item["value"] for item in session.send("Performance.getMetrics")["metrics"]}
        counters = {key: round((after[key] - baseline[key]) * 1000, 1)
                    for key in ("TaskDuration", "ScriptDuration", "LayoutDuration")
                    if key in after and key in baseline and after[key] >= baseline[key]}
        data = page.evaluate("""() => {
            const dom = performance.getEntriesByType('navigation')[0].domContentLoadedEventEnd;
            const resources = performance.getEntriesByType('resource').filter(r => r.startTime < dom);
            const found = resources.filter(r => r.responseEnd <= dom + 30)
                .sort((a, b) => b.responseEnd - a.responseEnd).slice(0, 8);
            return {
                started_before_dom: resources.length,
                finishing_near_dom: found.map(r => ({
                    host: new URL(r.name).hostname, type: r.initiatorType,
                    render_blocking: r.renderBlockingStatus,
                    start_ms: Math.round(r.startTime), end_ms: Math.round(r.responseEnd)
                }))
            };
        }""")
        emit(step="resource_summary", path=path, main_thread_ms=counters, **data)
        session.detach()
    # The adapter has already returned at this point. The load event is diagnostic only.
    try:
        page.wait_for_load_state("load", timeout=8000)
    except TimeoutError:
        pass
    emit(step="full_load", path=path, timing=values(page))
    orders_link = page.get_by_role("link", name=re.compile(r"^Заказы(?:\s+\d+)?$")).filter(visible=True).first
    emit(step="session_indicators", path=path, orders_link_visible=orders_link.is_visible())
    if route:
        emit(step="route", path=path, **socket_route(documents[-1] if documents else None, *route))


def run(kwork, resources, browser=None, route=False):
    stop = ROOT / "state" / "stop.flag"
    if not stop.is_file():
        raise SystemExit("The agency must be stopped.")
    profile = browser_profile(browser)
    if kwork and not profile.path.is_dir():
        raise SystemExit("The selected browser profile must be prepared before measuring Kwork.")
    driver = perf_counter()
    with single_worker(), sync_playwright() as playwright:
        profile.path.mkdir(parents=True, exist_ok=True)
        start = perf_counter()
        context = profile.launch(playwright)
        emit(step="startup", browser=profile.name, driver_ms=round((start - driver) * 1000, 1), browser_ms=ms(start))
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("chrome://version", wait_until="domcontentloaded")
            executable = page.locator("#executable_path").inner_text()
            switches = page.locator("#command_line").inner_text()
            proxy_names = sorted(set(re.findall(r"--(?:no-proxy-server|proxy-[a-z-]+|winhttp-proxy-resolver|use-system-proxy-resolver)(?=[=\s]|$)", switches)))
            emit(step="identity", executable=executable,
                 profile=page.locator("#profile_path").inner_text(), version=page.locator("#version").inner_text().splitlines()[0],
                 proxy_switches=proxy_names, extensions_disabled="--disable-extensions" in switches)
            started = perf_counter()
            page.goto('data:text/html,<h1 id=ready>Local timing</h1>', wait_until="domcontentloaded")
            ready = perf_counter()
            page.locator("#ready").wait_for(state="visible", timeout=2000)
            emit(step="local", navigation_ms=round((ready-started)*1000, 1), ready_wait_ms=ms(ready))
            if kwork:
                paths = ("/projects",) if resources else ("/projects", "/projects?c=41")
                for path in paths:
                    if not stop.is_file():
                        raise StopRead("worker_stop_changed")
                    started = perf_counter()
                    try:
                        public_list(page, path, resources, (executable, profile.path) if route else None)
                    except (StopRead, Error) as exc:
                        emit(step="project_list_stopped", path=path, elapsed_ms=ms(started),
                             reason=str(exc) if isinstance(exc, StopRead) else type(exc).__name__)
                        return 2
        finally:
            started = perf_counter()
            context.close()
            emit(step="shutdown", browser_ms=ms(started))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=BROWSERS, help="Override the agency browser for this run.")
    parser.add_argument("--route", action="store_true", help="Inspect the owning browser's established TCP connection on Windows.")
    parser.add_argument("--kwork", action="store_true", help="Time a maximum of two existing public listings.")
    parser.add_argument("--resources", action="store_true", help="Inspect durations and resource hosts for the first listing only.")
    arguments = parser.parse_args()
    if arguments.route and not arguments.kwork:
        parser.error("--route requires --kwork")
    raise SystemExit(run(arguments.kwork, arguments.resources, arguments.browser, arguments.route))
