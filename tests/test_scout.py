import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agency.codex import CodexResult
from agency.engine import Agency, eligible
from agency.kwork import connects_observation
from agency.portfolio_catalog import DIRECTIONS, priority_rank, service_directions
from agency.platform import PlatformError, Project, ProjectPage
from agency.sandbox import SandboxRun
from agency.sandbox_cases import BY_ID
from agency.scout import ScanReport, scan_pages
from agency.store import Store
from agency.telegram import Telegram


def listing(key, title, *, published=None, budget=900, description=""):
    return Project("sandbox", key, f"https://sandbox.invalid/projects/{key}", title, description,
                   budget, budget, "2 дня", published, "IT")


def test_sandbox_pages_sort_by_publication_and_keep_history(tmp_path):
    run = SandboxRun(tmp_path, BY_ID["05"])
    run.market.page_size = 1
    run.market.listings = (
        listing("older", "Сравню цены конкурентов", published="2025-11-20T12:00:00+03:00"),
        listing("later", "Внесу небольшую правку в работающий сайт", published="2025-12-20T12:00:00+03:00"),
    )
    run.store.update(scout_depth=2)
    assert asyncio.run(run.agency.scan()) == (2, 2)
    assert run.agency.last_scout_report.pages == 2
    assert {row["id"] for row in run.store.query("SELECT id FROM scout_catalog")} == {"05", "later"}
    assert run.store.query("SELECT published_at,category FROM scout_catalog WHERE id='later'") == [
        {"published_at": "2025-12-20T09:00:00.000000+00:00", "category": "IT"}]
    run.store.update(scout_depth=3)
    assert asyncio.run(run.agency.scan()) == (3, 3)
    assert (run.agency.last_scout_report.new, run.agency.last_scout_report.known) == (1, 2)
    assert run.store.query("SELECT state FROM scout_history WHERE project_id='later' ORDER BY seq") == [
        {"state": "new"}, {"state": "candidate"}]
    run.store.update(scout_depth=1)
    assert asyncio.run(run.run())["stage"] == "accepted"
    stages = {row["state"] for row in run.store.query("SELECT state FROM scout_history WHERE project_id='05'")}
    assert {"viewed", "analyzed", "awaiting_decision", "sent", "offered", "responded", "ordered", "closed"} <= stages
    assert run.store.query("SELECT scout_status,offer_connect_cost FROM scout_catalog WHERE id='05'") == [
        {"scout_status": "closed", "offer_connect_cost": 1}]


def test_page_cursor_reuse_stops_and_duplicate_ids_are_counted_once():
    item = listing("one", "Тестирование сайта")
    adapter = SimpleNamespace(scan_page=AsyncMock(side_effect=[
        ProjectPage((item,), "next"), ProjectPage((item,), None)]))
    assert asyncio.run(scan_pages(adapter, 5, lambda: False)) == ([item], 2)
    assert adapter.scan_page.await_args.kwargs == {"order": "published_desc"}
    repeat = SimpleNamespace(scan_page=AsyncMock(return_value=ProjectPage((item,), "next")))
    with pytest.raises(PlatformError, match="курсор"):
        asyncio.run(scan_pages(repeat, 5, lambda: False))
    assert repeat.scan_page.await_count == 2


def test_changed_content_is_reanalysed_but_countdown_is_not(tmp_path):
    store = Store(tmp_path / "db", simulation=True)
    card = listing("17", "Очистка Excel", description="Убрать дубли и сверить результат.")
    adapter = SimpleNamespace(name="sandbox", scan=AsyncMock(return_value=[card]), detail=AsyncMock(return_value=card))
    model = SimpleNamespace(analyze=AsyncMock(return_value=CodexResult({"projects": [{
        "project_id": "sandbox/17", "score": 92, "reason": "Синтетический ответ", "draft": None,
    }]}, "gpt-6-luna", "low", 0, {})))
    agency = Agency(store, [adapter], model)
    assert asyncio.run(agency.scan()) == (1, 1)
    assert agency.schedule_analysis() == 1
    assert agency.schedule_analysis() == 0
    assert asyncio.run(agency.process_one())
    assert agency.last_scout_report.ai_projects == 1
    row = store.query("SELECT * FROM scout_catalog")[0]
    assert row["feasibility"] == 92 and row["status"] == "analyzed"

    adapter.scan.return_value = [replace(card, listing_time="1 день")]
    assert asyncio.run(agency.scan()) == (1, 1)
    assert agency.schedule_analysis() == 0
    same = store.query("SELECT * FROM scout_catalog")[0]
    assert same["first_seen"] == row["first_seen"] and same["last_seen"] > row["last_seen"]
    assert same["content_hash"] == row["content_hash"]

    changed = replace(card, description="Убрать дубли.")
    adapter.scan.return_value = [changed]
    adapter.detail.return_value = changed
    asyncio.run(agency.scan())
    assert agency.schedule_analysis() == 1
    asyncio.run(agency.process_one())
    assert model.analyze.await_count == 2
    full = store.query("SELECT * FROM scout_catalog")[0]
    assert full["description"] == changed.description and full["content_hash"] != row["content_hash"]


def test_filters_and_connects_split_unavailable_from_free(tmp_path):
    settings = Store(tmp_path / "db", simulation=True).settings()
    for stem in ("Проверю сайт на ошибки", "Доработка PWA", "Создам простого Telegram-бота",
                 "Сравню предложения конкурентов и их цены", "Составить техническое задание"):
        assert eligible(listing("one", stem), settings) == (True, "")
    assert not eligible(listing("two", "Сбор базы живых и закрытых чатов ЖК"), settings)[0]
    assert not eligible(listing("three", "Тест игры в Steam"), settings)[0]
    assert eligible(listing("four", "Excel", budget=None), settings)[1] == "Бюджет не указан"
    assert eligible(listing("five", "Excel", budget=400), settings)[1] == "Бюджет ниже порога"
    assert eligible(listing("six", "Монтаж и реставрация старого фильма"),
                    dict(settings, scout_topics=["реставрация"])) == (True, "")
    assert connects_observation("Доступно коннектов: 10")[0] is None
    assert connects_observation("Доступно бесплатных коннектов: 3") == (3, "")
    assert connects_observation("Бесплатных коннектов: 3\n4 бесплатных коннекта")[0] is None


def test_legacy_project_and_telegram_report_are_readable_after_migration(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE projects(platform TEXT,id TEXT,url TEXT,title TEXT,description TEXT,
            budget_min INTEGER,budget_max INTEGER,listing_time TEXT,status TEXT,reason TEXT,first_seen TEXT,last_seen TEXT,
            PRIMARY KEY(platform,id));
            INSERT INTO projects VALUES('kwork','9','https://kwork.ru/projects/9/view','Совместимость Excel',
            'Старое описание',500,800,'3 часа','rejected','Старая причина','2026-01-01','2026-01-02');""")
    store = Store(path, simulation=True)
    assert store.query("SELECT published_at,category,offer_connect_cost,filter_pass FROM scout_catalog") == [
        {"published_at": None, "category": None, "offer_connect_cost": None, "filter_pass": 0}]
    assert store.query("SELECT source,state FROM scout_history") == [{"source": "existing_snapshot", "state": "rejected"}]
    report = ScanReport("2026-01-03", pages=2, new=2, known=1, passed=2, rejected=1, seconds=2, reasons={"Бюджет не указан": 1})
    report.next_scan = "07.12 20:00:00 МСК"
    store.save_scout_run(report)
    panel = Telegram("123456:LOCALTEST", 1, Agency(store, []), None, operator_only=True)
    text = panel.panel("scout")
    assert "3 проектов" in text and "страниц 2" in text and "Бюджет не указан — 1" in text
    assert "20:00:00 МСК" in text
    assert json.loads(store.query("SELECT report FROM scout_runs")[0]["report"])["ai_projects"] == 0
    asyncio.run(panel.bot.session.close())


def test_restore_initial_cursor_then_incremental_reuses_filter(tmp_path, monkeypatch):
    from agency import engine

    run = SandboxRun(tmp_path, BY_ID["05"])
    run.store.update(scout_mode="initial")
    first = listing("one", "Парсинг сайтов", published="2026-01-02T12:00:00+00:00")
    second = listing("two", "Тестирование сайтов", published="2026-01-01T12:00:00+00:00")
    run.market.page_size = 1
    run.market.listings = (first, second)
    actual_page = run.market.scan_page

    async def first_page(cursor, *, order):
        page = await actual_page(cursor, order=order)
        run.agency.stop()
        return page

    run.market.scan_page = AsyncMock(side_effect=first_page)
    assert asyncio.run(run.agency.scan()) == (1, 1)
    assert run.store.query("SELECT cursor,pages,end_reason FROM scout_walks") == [
        {"cursor": "1", "pages": 1, "end_reason": None}]
    assert run.store.settings()["scout_mode"] == "initial"

    reopened = SandboxRun(tmp_path, BY_ID["05"])
    reopened.market.page_size = 1
    reopened.market.listings = (first, second)
    reopened.market.scan_page = AsyncMock(wraps=reopened.market.scan_page)
    reopened.agency.resume()
    assert asyncio.run(reopened.agency.scan()) == (3, 3)
    assert [(call.args, call.kwargs) for call in reopened.market.scan_page.await_args_list] == [
        (("1",), {"order": "published_desc"}), (("2",), {"order": "published_desc"})]
    report = reopened.agency.last_scout_report
    assert report.resumed and report.new == report.pages == 3
    assert report.ends == {"sandbox": "exhausted"}
    assert reopened.store.settings()["scout_mode"] == "incremental"

    spy = Mock(wraps=engine.eligible)
    monkeypatch.setattr(engine, "eligible", spy)
    changed = replace(second, description="Проверить изменённые формы сайта")
    reopened.market.listings = (first, changed)
    assert asyncio.run(reopened.agency.scan()) == (3, 3)
    spy.assert_called_once()
    report = reopened.agency.last_scout_report
    assert (report.mode, report.new, report.known, report.changed, report.unchanged) == ("incremental", 0, 3, 1, 2)
    assert reopened.store.query("SELECT count(*) AS n FROM scout_catalog") == [{"n": 3}]


def test_thirteen_directions_and_scout_settings_work_while_stopped(tmp_path):
    assert len(DIRECTIONS) == 13
    for key, title in DIRECTIONS.items():
        assert key in service_directions(title), key
    row = {"title": "Проект", "description": "", "category": "Категория биржи"}
    assert priority_rank(row, ["sql", "категория биржи"]) == 1
    assert priority_rank(row, ["иначе"]) == 1
    store = Store(tmp_path / "settings.db", simulation=True)
    agency = Agency(store, [], stop_file=tmp_path / "stop.flag")
    agency.stop()

    async def exercise():
        panel = Telegram("123456:LOCALTEST", 1, agency, None, operator_only=True)
        message = SimpleNamespace(answer=AsyncMock())
        try:
            await panel.run_command(message, "scout_settings", "")
            buttons = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
            assert len([b for row in buttons for b in row if b.callback_data.startswith("ops:scout_category:")]) == 13
            assert {b.callback_data for row in buttons for b in row if b.callback_data.startswith("ops:scout_rubrics:")} == {
                "ops:scout_rubrics:favorites", "ops:scout_rubrics:all"}
            await panel.operator_callback(message, "scout_rubrics:all")
            assert store.settings()["scout_rubrics"] == "all"
            panel.change("scout_rubrics favorites")
            assert store.settings()["scout_rubrics"] == "favorites"
            await panel.operator_callback(message, "scout_mode:initial")
            await panel.operator_callback(message, "scout_depth:10")
            await panel.operator_callback(message, "scout_interval:15")
            await panel.operator_callback(message, "scout_category:b2b")
            settings = store.settings()
            assert (settings["scout_mode"], settings["scout_depth"], settings["scan_minutes"], settings["scout_categories"]) == (
                "initial", 10, 15, ["b2b"])
            assert agency.stopped() and not store.query("SELECT * FROM scout_walks")
        finally:
            await panel.bot.session.close()

    asyncio.run(exercise())


def test_kwork_scout_uses_new_then_rechecks_all_and_keeps_history(tmp_path):
    store = Store(tmp_path / "scout.sqlite3", simulation=True)
    project = replace(listing("42", "Excel", description="Excel"), platform="kwork")
    seen = []

    @asynccontextmanager
    async def session(*, rubrics, show):
        seen.append((rubrics, show))

        async def fetch(cursor, *, order):
            return ProjectPage((project,), end_reason="visible_end", order="feed")

        yield fetch

    adapter = SimpleNamespace(name="kwork", scan_scope="verified-pagination",
                              supports_scout_filters=True, scout_session=session)
    agency = Agency(store, [adapter], stop_file=tmp_path / "stop.flag", external_writes=False)
    store.update(scout_mode="initial", scout_rubrics="favorites")
    asyncio.run(agency.scan())
    assert store.settings()["scout_mode"] == "incremental"
    asyncio.run(agency.scan())
    assert agency.last_scout_report.known == 1 and agency.last_scout_report.unchanged == 1
    assert agency.last_scout_report.filters == {"kwork": {"rubrics": "favorites", "show": "new", "pages": 1}}

    store.write("UPDATE scout_walks SET started_at=? WHERE scope LIKE '%/favorites/all'",
                ("2000-01-01T00:00:00+00:00",))
    project = replace(project, budget_max=1500)
    asyncio.run(agency.scan())
    assert agency.last_scout_report.changed == 1 and agency.last_scout_report.known == 1
    store.update(scout_rubrics="all")
    asyncio.run(agency.scan())
    asyncio.run(agency.scan())
    assert seen == [("favorites", "all"), ("favorites", "new"), ("favorites", "all"),
                    ("all", "all"), ("all", "new")]
    assert store.query("SELECT count(*) AS n FROM scout_card_versions") == [{"n": 2}]
    assert store.query("SELECT count(*) AS n FROM projects") == [{"n": 1}]
