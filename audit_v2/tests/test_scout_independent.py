"""Independent Scout checks using SQLite and in-memory page sources."""
import asyncio
from dataclasses import replace

import pytest

from agency.acquisition import draft_for
from agency.codex import CodexResult
from agency.engine import Agency, eligible
from agency.kwork import Kwork
from agency.platform import MarketplaceRef, PlatformError, Project, ProjectPage
from agency.portfolio_catalog import DIRECTIONS, service_directions
from agency.store import DEFAULTS, Store


def project(index, description="Очистить 100 строк Excel и проверить количество дублей"):
    return Project("sandbox", str(index), f"https://sandbox.invalid/{index}", "Excel и очистка", description,
                   1000, 1500, published_at=f"2026-12-07T10:{index:02d}:00+03:00")


class MutablePages:
    name = "sandbox"
    scan_scope = "audit-offset"

    def __init__(self, ids, stop_after_head=None):
        self.ids = list(ids)
        self.cursors = []
        self.stop_after_head = stop_after_head

    async def scan_page(self, cursor, *, order):
        assert order == "published_desc"
        self.cursors.append(cursor)
        start = int(cursor or 0)
        if not cursor and self.stop_after_head:
            self.stop_after_head.touch()
        following = str(start + 2) if start + 2 < len(self.ids) else None
        return ProjectPage(tuple(project(i) for i in self.ids[start:start + 2]), following)


def make_store(tmp_path):
    return Store(tmp_path / "audit.sqlite3", simulation=True)


def test_pause_commit_and_restart_with_stable_pages(tmp_path):
    stop = tmp_path / "stop.flag"
    store = make_store(tmp_path)
    store.update(scout_mode="initial")
    source = MutablePages([6, 5, 4, 3], stop)
    asyncio.run(Agency(store, [source], stop_file=stop).scan())
    assert store.query("SELECT cursor,pages FROM scout_walks") == [{"cursor": "2", "pages": 1}]
    stop.unlink()
    source.stop_after_head = None
    reopened = make_store(tmp_path)
    run = Agency(reopened, [source], stop_file=stop)
    assert asyncio.run(run.scan()) == (4, 4)
    assert run.last_scout_report.resumed
    assert reopened.settings()["scout_mode"] == "incremental"
    assert source.cursors == [None, "2"]


@pytest.mark.xfail(strict=True, reason="Offset resume skips items shifted before cursor by a deletion")
def test_offset_resume_covers_items_shifted_after_close(tmp_path):
    stop = tmp_path / "stop.flag"
    store = make_store(tmp_path)
    source = MutablePages([6, 5, 4, 3], stop)
    asyncio.run(Agency(store, [source], stop_file=stop).scan())
    stop.unlink()
    source.stop_after_head = None
    source.ids = [5, 4, 3]
    reopened = make_store(tmp_path)
    asyncio.run(Agency(reopened, [source], stop_file=stop).scan())
    assert reopened.query("SELECT id FROM projects WHERE id='4'") == [{"id": "4"}]


@pytest.mark.xfail(strict=True, reason="Configured scan window has no watermark catch-up")
def test_incremental_catches_unseen_overflow_between_runs(tmp_path):
    store = make_store(tmp_path)
    store.update(scout_depth=1)
    source = MutablePages([6, 5])
    run = Agency(store, [source])
    asyncio.run(run.scan())
    source.ids = [9, 8, 7, 6, 5]
    asyncio.run(run.scan())
    assert store.query("SELECT id FROM projects WHERE id IN ('7','8','9') ORDER BY id") == [
        {"id": "7"}, {"id": "8"}, {"id": "9"},
    ]


@pytest.mark.xfail(strict=True, reason="Details are never refreshed when listing fingerprint is already cached")
def test_incremental_reanalyses_detail_only_revision(tmp_path):
    class Source(MutablePages):
        detail_calls = 0
        revision = "первая"

        async def detail(self, _project_id):
            self.detail_calls += 1
            return replace(project(6), description=f"Очистить Excel и сверить сумму. Версия: {self.revision}.")

    class Model:
        async def analyze(self, items):
            rows = [{"project_id": item["project_id"], "score": 80, "reason": "Проверено",
                     "actions": [], "draft": None} for item in items]
            return CodexResult({"projects": rows}, "fixture", "low", 0.0, {})

    async def check():
        source = Source([6])
        run = Agency(make_store(tmp_path), [source], Model())
        await run.scan()
        assert run.schedule_analysis() == 1
        assert await run.process_one()
        assert source.detail_calls == 1
        source.revision = "вторая"
        await run.scan()
        run.schedule_analysis()
        await run.process_one()
        assert source.detail_calls == 2

    asyncio.run(check())


def test_client_acquisition_local_score_has_no_effort_or_margin_model():
    simple = project(6, "Очистить дубликаты в Excel из 100 строк")
    broad = project(7, "Очистить дубликаты в Excel из 95 разнородных файлов под срок один час")
    assert [draft_for(item, DEFAULTS, 3000)[0] for item in (simple, broad)] == [95, 95]
    assert draft_for(replace(simple, budget_max=3001), DEFAULTS, 3000)[0] == 49


@pytest.mark.parametrize("category,title", [
    ("b2b", "Собрать контакты компаний по упаковке"),
    ("sheets", "Сверить два xlsx по ИНН"),
    ("parsing", "Парсинг открытого каталога"),
    ("python", "Скрипт Python для регулярной выгрузки"),
    ("telegram", "Бот Telegram для заявок"),
    ("python-fix", "Исправить баг Python"),
    ("web", "Доработка сайта"),
    ("web-qa", "Проверить сайт на мобильных устройствах"),
    ("prices", "Сравнить цены конкурентов"),
    ("dashboard", "Дашборд Excel с динамикой"),
    ("sql", "Ускорить SQL отчёт"),
    ("api", "Связать склад через webhook"),
    ("docs", "Описать процесс в BPMN"),
])
def test_dictionary_accepts_representative_phrase(category, title):
    assert len(DIRECTIONS) == 13
    assert category in service_directions(title)
    assert eligible(replace(project(6, ""), title=title), DEFAULTS)[0]


@pytest.mark.parametrize("title,description,expected", [
    ("Проверка кроссбраузерности", "Найти ошибки на iPhone и в Safari", True),
    ("Подключить уведомления CRM", "При изменении сделки передать событие в склад по REST", True),
    ("Обложка для видео", "Нужен дизайн обложки, примеры собраны в Excel", False),
    ("Снять рекламное видео", "План публикаций и финансовый отчёт уже подготовлены", False),
])
def test_commercial_filter_challenge_table(title, description, expected):
    assert eligible(replace(project(6, description), title=title), DEFAULTS)[0] is expected


def test_exchange_detail_denies_unnamed_operation_before_browser(tmp_path):
    adapter = Kwork(tmp_path, browser="chromium", permit=lambda _: True)
    ref = MarketplaceRef("17", "/track?id=17", "Синтетический заказ")
    with pytest.raises(PlatformError, match="канал"):
        adapter._detail_exchange(ref, "order")
