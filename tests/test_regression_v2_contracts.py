"""Replacement assertions for changed V2 behavior. The independent suite is left intact."""
from dataclasses import replace
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agency.acquisition import draft_for
from agency.engine import Agency
from agency.kwork import Kwork
from agency.platform import MarketplaceRef, PlatformError, Project, ProjectPage
from agency.store import DEFAULTS, Store


def test_unversioned_static_source_rechecks_the_head_on_restart(tmp_path):
    stop = tmp_path / "stop.flag"
    db = tmp_path / "db"
    source = SimpleNamespace(name="sandbox")
    first = Project("sandbox", "1", "", "Парсинг каталога", budget_max=1000)
    second = replace(first, id="2")
    cursors = []

    async def page(cursor, *, order):
        assert order == "published_desc"
        cursors.append(cursor)
        if len(cursors) == 1:
            stop.touch()
        return ProjectPage((first,), "2") if cursor is None else ProjectPage((second,))

    source.scan_page = AsyncMock(side_effect=page)
    original = Store(db, simulation=True)
    original.update(scout_mode="initial")
    assert asyncio.run(Agency(original, [source], stop_file=stop).scan()) == (1, 1)
    stop.unlink()
    reopened = Store(db, simulation=True)
    run = Agency(reopened, [source], stop_file=stop)
    assert asyncio.run(run.scan()) == (2, 2)
    assert cursors == [None, None, "2"]
    assert run.last_scout_report.resumed and reopened.settings()["scout_mode"] == "incremental"


def test_cold_start_benchmark_is_a_priority_and_complexity_controls_feasibility():
    small = Project("sandbox", "1", "", "Excel и очистка", "Очистить дубли в Excel из 100 строк", 1000, 1500)
    urgent = replace(small, description="Очистить дубли в Excel из 95 разнородных файлов под срок один час")
    a, b = draft_for(small, DEFAULTS, 3000), draft_for(urgent, DEFAULTS, 3000)
    assert a[0] == 95 and a[3]
    assert b[0] == 69 and not b[3]
    assert "срок" in b[2] and "мин." in b[2]
    assert draft_for(replace(small, budget_max=3001), DEFAULTS, 3000)[0] == a[0]


def test_exchange_checks_the_named_operation_before_creating_playwright(tmp_path, monkeypatch):
    from agency import kwork

    def never_launch():
        pytest.fail("A denied read must not initialize Playwright")

    operations = []
    monkeypatch.setattr(kwork, "sync_playwright", never_launch)

    def permit(operation):
        operations.append(operation)
        return operation != "read_order"

    adapter = Kwork(tmp_path, browser="chromium", permit=permit)
    target = MarketplaceRef("17", "/track?id=17", "Fixture")
    with pytest.raises(PlatformError, match="канал"):
        asyncio.run(adapter.read_order(target))
    assert operations == ["read_order"]
