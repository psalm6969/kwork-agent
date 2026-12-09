from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agency import kwork, kwork_exchange
from agency.browser_profile import CHROME_PROFILE, CHROMIUM_PROFILE, browser_profile
from stage0_kwork_read import open_page


def test_browser_paths_and_configuration_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("KWORK_BROWSER", raising=False)
    env_file = tmp_path / ".env"
    assert browser_profile(env_file=env_file).path == CHROMIUM_PROFILE
    env_file.write_text("KWORK_BROWSER=chrome\n", encoding="utf-8")
    assert browser_profile(env_file=env_file).path == CHROME_PROFILE
    monkeypatch.setenv("KWORK_BROWSER", "chromium")
    assert browser_profile(env_file=env_file).path == CHROMIUM_PROFILE
    assert browser_profile("chrome", env_file=env_file).path == CHROME_PROFILE
    assert CHROMIUM_PROFILE != CHROME_PROFILE
    with pytest.raises(RuntimeError, match="KWORK_BROWSER"):
        browser_profile("edge", env_file=env_file)
    with pytest.raises(RuntimeError, match="профиль другим браузером"):
        browser_profile("chromium", CHROME_PROFILE, env_file=env_file)


def test_chrome_fallback_has_its_original_channel_and_profile():
    launch = Mock()
    browser_profile("chrome").launch(SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch)))
    assert launch.call_args.kwargs["channel"] == "chrome"
    assert launch.call_args.kwargs["user_data_dir"] == CHROME_PROFILE


def test_real_playwright_chromium_with_marketplace_fixtures(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")

    pages = {
        "/projects": '<div data-category-id="41"><a href="/projects/99/view">Таблица Excel</a>'
                     '<time itemprop="datePublished" datetime="2026-12-07T15:00:00+03:00"></time>'
                     '<p>Желаемый бюджет: 900 ₽</p><p>Осталось: 2 дня</p></div>',
        "/projects?c=41": '<div><a href="/projects/99/view">Таблица Excel</a><p>Осталось: 2 дня</p>'
                          '<p>Длинное синтетическое описание задания с несколькими деталями.</p></div>',
        "/projects/99/view": '<title>Таблица Excel - Kwork</title><app-want-page><h1>Таблица Excel</h1>'
                             '<p>Удалить дубли в книге.</p><p>Желаемый бюджет: 900 ₽</p></app-want-page>',
        "/offers": '<main><h1>Мои отклики</h1><a href="/projects/99/view">Таблица Excel</a></main>',
        "/manage_orders": '<h1 class="manage-orders-empty__heading">Заказов пока нет</h1>',
        "/inbox": '<div class="chat__list-item"><span class="chat__list-user">Демо</span>'
                  '<span class="chat__list-message">Синтетическое превью</span></div>',
    }
    opened = []
    contexts = set()

    def intercepted_open(page, path):
        if page.context not in contexts:
            contexts.add(page.context)

            def serve(route):
                if not route.request.url.startswith("https://kwork.ru/"):
                    route.abort()
                    return
                relative = route.request.url.removeprefix("https://kwork.ru")
                if route.request.resource_type == "document":
                    opened.append(relative)
                route.fulfill(status=200 if relative in pages else 404, content_type="text/html; charset=utf-8",
                              body=pages.get(relative, "Fixture not found"))

            page.context.route("**/*", serve)
        open_page(page, path)

    monkeypatch.setattr(kwork, "open_page", intercepted_open)
    monkeypatch.setattr(kwork_exchange, "open_page", intercepted_open)
    adapter = kwork.Kwork(tmp_path, browser="chromium",
                         permit=lambda operation: operation in {"scan", "detail", "list_orders", "inbox_previews", "history"})
    found = adapter._scan()
    assert [item.id for item in found] == ["99"] and adapter.last_scan_pages == 2
    assert found[0].published_at == "2026-12-07T15:00:00+03:00" and found[0].category == "41"
    detail = adapter._detail("99")
    assert detail.budget_max == 900 and "Удалить дубли" in detail.description
    assert adapter._index("order") == []
    assert adapter._inbox_preview()[0].text == "Синтетическое превью"
    assert adapter._reconcile("99")
    with adapter._page(operation="scan") as page:
        intercepted_open(page, "/projects")
        page.evaluate("localStorage.setItem('fixture_session', 'persisted')")
    with adapter._page(operation="scan") as page:
        intercepted_open(page, "/projects")
        assert page.evaluate("localStorage.getItem('fixture_session')") == "persisted"
    assert set(opened) == set(pages)
    assert not any("/new_offer" in path for path in opened)
