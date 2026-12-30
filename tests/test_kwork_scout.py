import asyncio
from pathlib import Path

import pytest

from agency.kwork import Kwork, listing_path
from agency.platform import PlatformError
from agency.scout import scan_pages


FIXTURES = Path(__file__).parent / "fixtures" / "kwork_scout"


@pytest.mark.parametrize("href", [
    "https://example.invalid/projects?page=2", "/inbox", "javascript:next()",
    "/projects?page=2&page=1", "/projects?token=opaque", "/projects#next", "/projects?a=2&page=2", "/projects?view=2",
])
def test_unsafe_listing_links_are_rejected(href):
    with pytest.raises(PlatformError):
        listing_path(href)


def test_browser_reads_sort_next_end_and_balance_only_on_offline_snapshots(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from agency import kwork
    from stage0_kwork_read import BASE, open_page

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    files = {"/projects": "sort.html", "/projects?sort=newest": "first.html",
             "/projects?page=2&sort=newest": "last.html"}
    requested = []
    installed = set()

    def from_snapshot(page, path):
        context = page.context
        if context not in installed:
            installed.add(context)

            def serve(route):
                address = route.request.url.removeprefix(BASE)
                if address not in files:
                    route.abort()
                    return
                requested.append(address)
                route.fulfill(status=200, content_type="text/html; charset=utf-8", path=FIXTURES / files[address])

            context.route("**/*", serve)
        open_page(page, path)

    monkeypatch.setattr(kwork, "open_page", from_snapshot)
    observed = []
    browser = Kwork(tmp_path, browser="chromium", permit=lambda operation: operation == "scan_paginated",
                    update_connects=observed.append)
    projects, pages = asyncio.run(scan_pages(browser, 10, lambda: False))
    assert pages == 2 and [row.id for row in projects] == ["301", "300"]
    assert requested == ["/projects", "/projects?sort=newest", "/projects?page=2&sort=newest"]
    assert observed == [3]
    assert len(installed) == 1

    last = asyncio.run(browser.scan_page("/projects?page=2&sort=newest", order="published_desc"))
    assert last.next_cursor is None and last.end_reason == "exhausted"
    limited = Kwork(tmp_path, browser="chromium", permit=lambda operation: operation == "scan")
    with pytest.raises(PlatformError, match="не допущена"):
        asyncio.run(limited.scan_page("/projects?page=2&sort=newest", order="published_desc"))


    with sync_playwright() as playwright:
        context = browser.browser.launch(playwright, accept_downloads=False)
        try:
            context.route("**/*", lambda route: route.abort())
            page = context.pages[0]
            page.set_content("<header>Доступно коннектов: 12</header>")
            assert browser._read_connects(page) == (None, "показан только общий остаток")
            page.set_content("<main>Бесплатных коннектов: 5</main>")
            assert browser._read_connects(page) == (None, "явная надпись найдена вне подтверждённого виджета баланса")
            page.set_content("<nav><span data-connects-balance>Бесплатных коннектов: 2</span>"
                             "<span data-connects-balance>Бесплатных коннектов: 3</span></nav>")
            assert browser._read_connects(page) == (None, "противоречивые значения бесплатного остатка")
        finally:
            context.close()


def test_numbered_widget_follows_native_order_in_one_session(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from agency import kwork
    from stage0_kwork_read import open_page

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    html = """<main>
      <article><a href="/projects/61/view">Очистка Excel</a><div>Желаемый бюджет: 500 ₽</div><div>Осталось: 2 дня</div></article>
      <div class="pagination"><div class="pagination__item active">1</div><div class="pagination__item">2</div>
      <div class="pagination__item pagination__arrow pagination__arrow--next">Next</div></div>
      <script>
      document.querySelector('.pagination__arrow--next').onclick=()=>{
        let link=document.querySelector('article a');
        link.href='/projects/60/view'; link.textContent='Сводка CSV';
        history.pushState(null, '', '/projects?a=1&page=2');
        document.querySelector('.pagination__item').classList.remove('active');
        document.querySelectorAll('.pagination__item')[1].classList.add('active');
        document.querySelector('.pagination__arrow--next').remove();
      };
      </script></main>"""

    def fixture(page, path):
        page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        open_page(page, path)

    monkeypatch.setattr(kwork, "open_page", fixture)
    adapter = Kwork(tmp_path, browser="chromium", permit=lambda operation: operation == "scan_paginated")
    async def inspect_feed():
        async with adapter.scout_session() as fetch:
            first = await fetch(None, order="published_desc")
            last = await fetch(first.next_cursor, order="published_desc")
            return first, last

    first, last = asyncio.run(inspect_feed())
    assert first.order == last.order == "feed"
    assert last.next_cursor is None and last.end_reason == "visible_end"
    projects, count = asyncio.run(scan_pages(adapter, 10, lambda: False))
    assert count == 2 and [item.id for item in projects] == ["61", "60"]
    assert all(item.published_at is None for item in projects)


def test_browser_confirms_filters_and_stops_if_pagination_loses_them(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from agency import kwork
    from stage0_kwork_read import BASE, open_page

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    offer_labels = {"new": "\u041d\u043e\u0432\u044b\u0435",
                    "all": "\u0412\u0441\u0435 \u043f\u0440\u0435\u0434\u043b\u043e\u0436\u0435\u043d\u0438\u044f"}
    budget = "\u0416\u0435\u043b\u0430\u0435\u043c\u044b\u0439 \u0431\u044e\u0434\u0436\u0435\u0442"
    remaining = "\u041e\u0441\u0442\u0430\u043b\u043e\u0441\u044c"
    requested = []
    contexts = set()
    pages = {"/projects?a=1&view=0": ("mine", "new", 10, "/projects?a=1&page=2&view=0"),
             "/projects?a=1&page=2&view=0": ("mine", "all", 11, None),
             "/projects?c=all": ("all", "all", 12, None)}

    def fixture(page, path):
        def serve(route):
            path = route.request.url.removeprefix(BASE)
            requested.append(path)
            scope, show, project, next_page = pages[path]
            follow = f'<a rel="next" href="{next_page}">Next</a>' if next_page else ""
            html = f"""
            <div class="projects-filter__rubrics-switcher"><input type="radio" name="rubricsType" value="{scope}" checked></div>
            <div class="custom-switcher__header"><div class="custom-switcher__header-value">{offer_labels[show]}</div>
            <div class="custom-switcher__list-item"></div></div>
            <article><a href="/projects/{project}/view">Excel</a><div>{budget}: 850</div><div>{remaining}: 2</div></article>
            {follow}"""
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

        if page.context not in contexts:
            contexts.add(page.context)
            page.context.route("**/*", serve)
        open_page(page, path)

    monkeypatch.setattr(kwork, "open_page", fixture)
    adapter = Kwork(tmp_path, browser="chromium", permit=lambda operation: operation == "scan_paginated")

    async def exercise():
        async with adapter.scout_session(rubrics="favorites", show="new") as fetch:
            first = await fetch(None, order="published_desc")
            assert [item.id for item in first.projects] == ["10"]
            with pytest.raises(PlatformError):
                await fetch(first.next_cursor, order="published_desc")
        async with adapter.scout_session(rubrics="all", show="all") as fetch:
            all_projects = await fetch(None, order="published_desc")
            assert [item.id for item in all_projects.projects] == ["12"]

    asyncio.run(exercise())
    assert requested == list(pages)


def test_offer_history_checks_native_second_page_outside_main(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from agency import kwork
    from stage0_kwork_read import open_page

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    html = """<h1>Мои отклики</h1><div><a href='/projects/11'>Первый проект</a></div>
      <div class='pagination'><div class='pagination__item active'>1</div><div class='pagination__item'>2</div>
      <div class='pagination__item pagination__arrow pagination__arrow--next'>Next</div></div>
      <script>document.querySelector('.pagination__arrow--next').onclick=()=>{
      document.querySelector('a').href='/projects/22'; history.pushState(null,'','/offers?page=2');
      document.querySelector('.pagination__item.active').classList.remove('active');
      document.querySelectorAll('.pagination__item')[1].classList.add('active');
      document.querySelector('.pagination__arrow--next').remove();};</script>"""
    installed = set()

    def fixture(page, path):
        if page.context not in installed:
            installed.add(page.context)
            page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        open_page(page, path)

    monkeypatch.setattr(kwork, "open_page", fixture)
    adapter = Kwork(tmp_path, browser="chromium", permit=lambda operation: operation == "history")
    with adapter._page(operation="history") as page:
        assert adapter._history(page, "22", verify_absence=True)
        assert page.url.endswith("/offers?page=2")
        assert not adapter._history(page, "99", verify_absence=True)
        assert page.url.endswith("/offers?page=2")
