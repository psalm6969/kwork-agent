"""Independent regression probes using only temporary databases and synthetic inputs."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agency.engine import Agency
from agency.main import scheduler
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor
from agency.platform import MarketplaceDetails, MarketplaceRef, PlatformError, Project, ProjectPage
from agency.store import Store


def test_hourly_all_only_covers_configured_window(tmp_path):
    class Source:
        name = "kwork"
        scan_scope = "verified-pagination"
        supports_scout_filters = True
        calls = []

        @asynccontextmanager
        async def scout_session(self, *, rubrics, show):
            async def fetch(cursor, *, order):
                return await self.scan_page(cursor, order=order, rubrics=rubrics, show=show)
            yield fetch

        async def scan_page(self, cursor, *, order, rubrics, show):
            self.calls.append((cursor, rubrics, show))
            p = int(cursor or 1)
            ids = ("31", "32", "33", "34") if show == "all" else ("31", "32", "33")
            pid = ids[p - 1]
            card = Project("kwork", pid, f"https://kwork.ru/projects/{pid}/view",
                           "Сводка CSV", "Подготовить итог по продажам", budget_max=1100)
            return ProjectPage((card,), str(p + 1) if p < len(ids) else None, "visible_end")

    store = Store(tmp_path / "scout.db", simulation=True)
    store.update(scout_depth=3, scout_rubrics="favorites", scout_mode="incremental")
    adapter = Source()
    run = Agency(store, [adapter], external_writes=False)
    assert asyncio.run(run.scan()) == (3, 3)
    assert adapter.calls == [(None, "favorites", "all"), ("2", "favorites", "all"), ("3", "favorites", "all")]
    assert run.last_scout_report.ends["kwork"] == "depth"
    assert asyncio.run(run.scan()) == (3, 3)
    assert adapter.calls[-3:] == [(None, "favorites", "new"), ("2", "favorites", "new"), ("3", "favorites", "new")]
    earlier = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat()
    store.write("UPDATE scout_walks SET started_at=? WHERE scope LIKE '%/all'", (earlier,))
    assert asyncio.run(run.scan()) == (3, 3)
    assert adapter.calls[-3:] == [(None, "favorites", "all"), ("2", "favorites", "all"), ("3", "favorites", "all")]
    assert store.query("SELECT id FROM projects WHERE id='34'") == []


def test_partial_credit_remains_subject_to_reconciliation(tmp_path):
    store = Store(tmp_path / "finance.db")
    bridge = MarketOrders(Agency(store, []))
    bridge.register_reference("kwork", "order", MarketplaceRef("51", "/track?id=51", "Синтетический заказ"))
    observed = store.observe_market_finance("kwork", "51", expected=100000,
                                            events=(("synthetic-receipt", "income", 25000),), unpaid=False)
    assert store.query("SELECT amount_kopecks FROM market_finance") == [{"amount_kopecks": 25000}]
    assert observed != "confirmed"


def test_scout_detail_timeout_does_not_end_main_scheduler(tmp_path):
    from unittest.mock import AsyncMock

    store = Store(tmp_path / "worker.db", simulation=True)
    run = Agency(store, [], external_writes=False)
    run.scan = AsyncMock(side_effect=PlatformError("Синтетический таймаут чтения деталей"))
    run.send_one = AsyncMock(side_effect=lambda: run.stop())
    asyncio.run(scheduler(run))
    assert run.send_one.await_count == 1 or store.settings()["paused"]


def test_full_auto_does_not_reuse_QA_after_remote_brief_changes(tmp_path):
    ref = MarketplaceRef("52", "/track?id=52", "Сводка продаж")

    class Source:
        name = "kwork"

        async def read_order(self, ref):
            return MarketplaceDetails(ref, "Сводка продаж только за декабрь", (), (),
                                      "active", None, (), None, "updated")

    store = Store(tmp_path / "orders.db")
    store.update(mode="full_auto", mvp_verified=True)
    orders = OrderExecutor(tmp_path / "orders", store)
    agency = Agency(store, [Source()], orders=orders)
    bridge = MarketOrders(agency)
    bridge.register_reference("kwork", "order", ref)
    store.write("UPDATE market_records SET brief=?,status='active' WHERE remote_id='52'", ("Сводка продаж за весь год",))
    local = asyncio.run(bridge.import_order("kwork", "52", {"kind": "sales_summary", "source": "input.csv"}))
    (orders.workspace(local) / "input" / "input.csv").write_text("category,amount\nA,2.50\n", encoding="utf-8")
    assert orders.run(local).status == "qa_passed"
    advanced = asyncio.run(bridge.advance("kwork", "52"))
    assert "action" not in advanced, "A stale result reached the delivery staging boundary"


def test_absent_release_still_blocks_full_auto_activation(tmp_path):
    from agency.release import permits_kwork

    store = Store(tmp_path / "release.db")
    store.update(mvp_verified=True)
    stop = tmp_path / "stop.flag"
    agency = Agency(store, [SimpleNamespace(name="kwork", requires_release=True)], stop_file=stop)
    assert permits_kwork(store, stop, modes={"dry_run"})("scan_paginated")
    assert not agency.activate()
    stop.touch()
    assert not permits_kwork(store, stop, modes={"dry_run"})("scan_paginated")


def test_client_acquisition_inherits_requested_all_rubrics(tmp_path):
    from agency.acquisition import Acquisition

    seen = []

    class Source:
        name = "kwork"
        scan_scope = "verified-pagination"
        supports_scout_filters = True

        async def scan_page(self, cursor, *, order):
            return ProjectPage((), end_reason="visible_end")

        @asynccontextmanager
        async def scout_session(self, *, rubrics, show):
            seen.append((rubrics, show))
            yield self.scan_page

    store = Store(tmp_path / "acq.db", simulation=True)
    settings = dict(store.settings(), scout_rubrics="all")
    acquisition = Acquisition(store, Source(), master_stop=tmp_path / "stop.flag", cold_settings=settings)
    assert asyncio.run(acquisition.collect()) == 0
    assert seen == [("all", "all")]
