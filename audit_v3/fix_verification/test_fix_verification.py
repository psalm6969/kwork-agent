"""Offline checks of the production entry points for V3-01 through V3-06."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sys
from types import SimpleNamespace

import pytest

from agency import acquisition, kwork, kwork_exchange, main, resilience
from agency.engine import Agency
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor, digest
from agency.platform import (
    MarketplaceAttachment, MarketplaceDetails, MarketplaceRef, MarketplaceTransfer,
    PlatformError, Project, ProjectPage, Submission,
)
from agency.release import permits_kwork, record_kwork_acceptance
from agency.store import Store
from agency.telegram import Telegram
from stage0_kwork_read import open_page


REF = MarketplaceRef("81", "/track?id=81", "Сводка продаж")
INPUT = MarketplaceAttachment("sales", "sales.csv")
CSV = "category,amount\nA,12.25\nB,7.75\n"


def open_bridge(root, source, *, db_name="audit.sqlite3"):
    store = Store(root / db_name)
    stop = root / "stop.flag"
    orders = OrderExecutor(root / "orders", store)
    return store, MarketOrders(Agency(store, [source], stop_file=stop, orders=orders)), orders


async def prepare_order(bridge, orders, *, run=True):
    bridge.register_reference("kwork", "order", REF)
    await bridge.refresh_details("kwork", "order", REF.key)
    identity = await bridge.import_order("kwork", REF.key, {"kind": "sales_summary", "source": INPUT.name})
    if run:
        (orders.workspace(identity) / "input" / INPUT.name).write_text(CSV, encoding="utf-8")
        assert orders.run(identity).status == "qa_passed"
    return identity


@pytest.mark.parametrize("change", ["before_final_check", "after_final_check", "after_text_limit"])
def test_delivery_requires_latest_brief_at_click(tmp_path, monkeypatch, change):
    original = "Сводка продаж за 2026 год"
    if change == "after_text_limit":
        original = "Одинаковое описание " * 650 + original
    updated = original.replace("2026 год", "декабрь 2026 года")
    clicked = []
    render = {"brief": original}

    def local_order(page, path):
        if change == "before_final_check":
            mutation = "brief.textContent = 'Сводка продаж только за декабрь';"
        elif change == "after_final_check":
            mutation = "setTimeout(() => { brief.textContent = 'Сводка продаж только за декабрь'; button.disabled = false; }, 2300);"
        else:
            mutation = ""
        disabled = "disabled" if change == "after_final_check" else ""
        html = f"""<main data-order-id="81" data-order-state="active">
          <p data-order-brief>{render['brief']}</p>
          <a href="/file/sales" data-attachment-id="sales" download="sales.csv">sales.csv</a>
          <form><input type="file"><button type="button" {disabled}>Сдать заказ</button></form>
          <script>
            const brief = document.querySelector('[data-order-brief]');
            const button = document.querySelector('button');
            document.querySelector('input').onchange = () => {{ {mutation} }};
            button.onclick = () => {{ console.log('AUDIT_SUBMIT ' + brief.textContent.slice(-50));
              let r = document.createElement('p'); r.textContent = 'Заказ отправлен на проверку';
              document.querySelector('main').append(r); }};
          </script>
        </main>"""
        page.on("console", lambda message: clicked.append(message.text) if message.text.startswith("AUDIT_SUBMIT") else None)
        page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        open_page(page, path)

    monkeypatch.setattr(kwork_exchange, "open_page", local_order)
    store = Store(tmp_path / "audit.sqlite3")
    profile = tmp_path / "chromium"
    profile.mkdir()
    stop = tmp_path / "stop.flag"
    source = kwork.Kwork(profile, browser="chromium", permit=permits_kwork(store, stop, modes={"semi_auto"}, writes=True))
    store, bridge, orders = open_bridge(tmp_path, source)
    store.update(mode="semi_auto", mvp_verified=True)
    record_kwork_acceptance(store, ("upload_order_file", "deliver_order_file"), "local-fixture-only")

    async def case():
        await prepare_order(bridge, orders)
        action = await bridge.stage_fresh_delivery("kwork", REF.key)
        assert bridge.actions.decide(action, True, 1)
        if change == "after_text_limit":
            assert original[:12000] == updated[:12000]
            render["brief"] = updated
        if change == "before_final_check":
            with pytest.raises(PlatformError, match="ТЗ, вложения или состояние заказа изменились"):
                await bridge.execute_approved(action)
            assert store.query("SELECT phase FROM action_phases WHERE id=?", (action,)) == [{"phase": "upload_attempt"}]
        else:
            try:
                await bridge.execute_approved(action)
            except PlatformError:
                pass
        assert not clicked, (clicked, bridge.actions.get(action)["state"])
        assert bridge.actions.get(action)["state"] != "confirmed"

    asyncio.run(case())


class OrderFeed:
    name = "kwork"
    supports_transfer_evidence = True

    def __init__(self):
        self.details = MarketplaceDetails(REF, "Сводка продаж", attachments=(INPUT,), observed_state="active")
        self.uploads = self.downloads = 0

    async def read_order(self, ref):
        assert (ref.key, ref.path) == (REF.key, REF.path)
        return self.details

    async def download_order_attachment(self, ref, attachment, target, before, *, expected_revision, record_saved):
        before()
        self.downloads += 1
        target.write_text(CSV, encoding="utf-8")
        record_saved(digest(target))
        raise PlatformError("Fixture disconnected after saving")

    async def deliver_order_file(self, ref, artifact, before, *, expected_revision):
        before({"phase": "upload_attempt", "receipts": []})
        self.uploads += 1
        self.details = replace(self.details, transfers=(MarketplaceTransfer("receipt-1", artifact.name, digest(artifact), "uploaded"),))
        before({"phase": "submit_attempt"})
        return Submission("unknown", "Fixture disconnected after submit")


@pytest.mark.parametrize("case,events,terms,wanted", [
    ("partial", (("p", "income", 25000),), {}, {"partial"}),
    ("complete_with_fee", (("p", "income", 25000), ("p2", "income", 75000), ("c", "commission", 10000)),
     {"expected_commission_kopecks": 10000}, {"confirmed"}),
    ("partial_refund", (("p", "income", 100000), ("r", "refund", 20000)), {}, {"partial"}),
    ("full_refund", (("p", "income", 100000), ("c", "commission", 10000), ("r", "refund", 90000)),
     {"expected_commission_kopecks": 10000}, {"refunded"}),
    ("unexpected_unbounded_fee", (("p", "income", 100000), ("c", "commission", 99000)), {}, {"unknown", "partial"}),
    ("zero_credit_and_zero_net", (("p", "income", 100000), ("c", "commission", 100000)), {}, {"unknown"}),
])
def test_finance_terminal_states_respect_order_terms(tmp_path, case, events, terms, wanted):
    source = OrderFeed()
    store, bridge, _ = open_bridge(tmp_path, source)
    bridge.register_reference("kwork", "order", REF)
    source.details = replace(source.details, expected_kopecks=100000, finance=events, **terms)
    for _ in range(2):
        asyncio.run(bridge.refresh_details("kwork", "order", REF.key))
    assert store.query("SELECT count(*) AS n FROM market_finance") == [{"n": len(events)}]
    settlement = store.query("SELECT state,net_kopecks,expected_net_kopecks FROM market_settlements")[0]
    assert settlement["state"] in wanted, (case, settlement)


def test_finance_conflicting_receipt_cannot_overwrite_or_double_count(tmp_path):
    source = OrderFeed()
    store, bridge, _ = open_bridge(tmp_path, source)
    bridge.register_reference("kwork", "order", REF)
    source.details = replace(source.details, expected_kopecks=100000, finance=(("p", "income", 25000),))
    asyncio.run(bridge.refresh_details("kwork", "order", REF.key))
    source.details = replace(source.details, finance=(("later", "income", 20000), ("p", "income", 30000)))
    asyncio.run(bridge.refresh_details("kwork", "order", REF.key))
    assert store.query("SELECT event_id,amount_kopecks FROM market_finance") == [{"event_id": "p", "amount_kopecks": 25000}]
    assert store.query("SELECT state FROM market_settlements") == [{"state": "partial"}]
    assert store.query("SELECT 1 FROM errors WHERE category='Kwork · финансовая сверка'")


class Listing:
    name = "kwork"
    scan_scope = "verified-pagination"
    supports_scout_filters = True
    access_reason = "Fixture access disabled"

    def __init__(self, pages=1, permit=lambda _: True):
        self.pages = pages
        self.permit = permit
        self.calls = []

    @staticmethod
    def project(key):
        return Project("kwork", key, f"https://kwork.ru/projects/{key}/view", "Сводка Excel", budget_max=800)

    async def scan_page(self, cursor, *, order):
        raise AssertionError("Filtered Kwork must use its scoped session")

    async def detail(self, key):
        return self.project(key)

    @asynccontextmanager
    async def scout_session(self, *, rubrics, show):
        async def fetch(cursor, *, order):
            assert self.permit("scan_paginated")
            page = int(cursor or 1)
            self.calls.append((rubrics, show, page))
            key = "707" if show == "all" and page == 7 else str(page)
            return ProjectPage((self.project(key),), str(page + 1) if page < self.pages else None,
                               "visible_end", "feed")
        yield fetch


def expire_all(store):
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat()
    store.write("UPDATE scout_walks SET started_at=? WHERE scope LIKE '%/all'", (cutoff,))


def test_worker_keeps_running_real_queue_after_detail_timeout(tmp_path, monkeypatch):
    class TimeoutThenOK(Listing):
        details = 0

        async def detail(self, key):
            self.details += 1
            if self.details == 1:
                assert worker.enqueue_order(local)
                raise PlatformError("navigation_failed_or_timed_out")
            return self.project(key)

    source = TimeoutThenOK()
    store = Store(tmp_path / "worker.sqlite3", simulation=True)
    orders = OrderExecutor(tmp_path / "orders", store)
    worker = Agency(store, [source], orders=orders, stop_file=tmp_path / "stop.flag", external_writes=False)
    local = "audit-csv"
    orders.create(local, "Сводка продаж", {"kind": "sales_summary", "source": INPUT.name})
    (orders.workspace(local) / "input" / INPUT.name).write_text(CSV, encoding="utf-8")
    clock = [1.0]
    notices = []

    async def notify():
        notices.append(store.query("SELECT status FROM orders WHERE id=?", (local,))[0]["status"])
        if len(notices) >= 3:
            worker.stop()

    async def tick(seconds):
        clock[0] += 16

    async def case():
        await worker.scan(mode="initial")
        store.verify_scout_detail(source.project("1"))
        store.write("UPDATE projects SET status='analyzed' WHERE platform='kwork' AND id='1'")
        store.write("UPDATE scout_detail_revisions SET verified_at='2001-01-01T00:00:00+00:00'")
        monkeypatch.setattr(resilience, "monotonic", lambda: clock[0])
        monkeypatch.setattr(main.asyncio, "sleep", tick)
        await main.scheduler(worker, SimpleNamespace(notifications=notify))
        assert source.details == 2
        assert "qa_passed" in notices[1:]
        assert store.query("SELECT 1 FROM errors WHERE category='Scout'")

    asyncio.run(case())


@pytest.mark.parametrize("rubrics", ["favorites", "all"])
def test_telegram_setting_reaches_production_acquisition_cli(tmp_path, monkeypatch, capsys, rubrics):
    state = tmp_path / "state"
    store = Store(state / "agency.sqlite3")
    owner = Telegram("123456:LOCALTEST", 7, Agency(store, []), None)
    assert "Рубрики" in owner.change(f"scout_rubrics {rubrics}")
    scout = Listing()

    def adapter(**args):
        scout.permit = args["permit"]
        return scout

    actual_worker_lock = main.single_worker
    monkeypatch.setattr(main, "single_worker", lambda: actual_worker_lock(state))
    monkeypatch.setattr(kwork, "Kwork", adapter)
    monkeypatch.setattr(acquisition, "ROOT", tmp_path)
    monkeypatch.setattr(acquisition, "DATABASE", tmp_path / "acq" / "projects.sqlite3")
    monkeypatch.setattr(sys, "argv", ["acquisition", "--owner-authorized-read"])
    acquisition.main()
    assert json.loads(capsys.readouterr().out)["mode"] == "CLIENT_ACQUISITION"
    assert scout.calls == [(rubrics, "all", 1)]


def test_depth_is_persistent_and_upgraded_hourly_scan_has_bounded_coverage(tmp_path):
    db = tmp_path / "legacy.sqlite3"
    store = Store(db, simulation=True)
    assert store.settings()["scout_depth"] == 10
    store.update(scout_depth=3, scout_rubrics="all")
    store = Store(db, simulation=True)
    assert store.settings()["scout_depth"] == 3
    scout = Listing(pages=11)
    agency = Agency(store, [scout], external_writes=False)
    assert asyncio.run(agency.scan()) == (3, 3)
    assert scout.calls[-1] == ("all", "all", 3)
    panel = Telegram("123456:LOCALTEST", 7, agency, None)
    assert panel.change("scout_depth 10") == "scout_depth = 10"
    assert "допустимый" in panel.change("scout_depth 11")
    assert asyncio.run(agency.scan()) == (10, 10)
    assert scout.calls[-1] == ("all", "new", 10)
    assert not store.query("SELECT 1 FROM projects WHERE id='707'")
    expire_all(store)
    assert asyncio.run(agency.scan()) == (10, 10)
    assert scout.calls[-10:] == [("all", "all", page) for page in range(1, 11)]
    assert store.query("SELECT 1 FROM projects WHERE id='707'")
    assert not store.query("SELECT 1 FROM projects WHERE id='11'")
    assert agency.last_scout_report.ends == {"kwork": "depth"}


def test_restart_reconciles_upload_and_download_without_repeating_calls(tmp_path):
    async def case():
        source = OrderFeed()
        store, bridge, orders = open_bridge(tmp_path, source)
        store.update(mode="semi_auto", mvp_verified=True)
        record_kwork_acceptance(store, ("download_order_attachment", "upload_order_file", "deliver_order_file"), "local-fixture-only")
        local = await prepare_order(bridge, orders, run=False)
        download = bridge.stage_download("kwork", REF.key, INPUT.key)
        assert bridge.actions.decide(download, True, 1)
        with pytest.raises(PlatformError):
            await bridge.execute_approved(download)
        store, bridge, orders = open_bridge(tmp_path, source)
        store.recover()
        assert await bridge.reconcile_action(download)
        with pytest.raises(PermissionError):
            await bridge.execute_approved(download)
        assert orders.run(local).status == "qa_passed"
        delivery = await bridge.stage_fresh_delivery("kwork", REF.key)
        assert bridge.actions.decide(delivery, True, 1)
        assert (await bridge.execute_approved(delivery)).state == "unknown"
        store, bridge, _ = open_bridge(tmp_path, source)
        store.recover()
        assert not await bridge.reconcile_action(delivery)
        assert store.query("SELECT 1 FROM action_phases WHERE id=? AND phase='upload_confirmed'", (delivery,))
        receipt = source.details.transfers[0]
        source.details = replace(source.details, transfers=(replace(receipt, sha256="0" * 64, state="submitted"),))
        assert not await bridge.reconcile_action(delivery)
        source.details = replace(source.details, transfers=(replace(receipt, state="submitted"),))
        assert await bridge.reconcile_action(delivery)
        assert not await bridge.reconcile_action(delivery)
        with pytest.raises(PermissionError):
            await bridge.execute_approved(delivery)
        assert (source.downloads, source.uploads) == (1, 1)

    asyncio.run(case())


def test_one_shot_reconcile_recovers_interrupted_executing_download(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    source = OrderFeed()
    store = Store(state / "agency.sqlite3")
    orders = OrderExecutor(tmp_path / "orders", store)
    stop = state / "stop.flag"
    bridge = MarketOrders(Agency(store, [source], stop_file=stop, orders=orders))

    async def case():
        local = await prepare_order(bridge, orders, run=False)
        action = bridge.stage_download("kwork", REF.key, INPUT.key)
        assert bridge.actions.decide(action, True, 1)
        payload = bridge.actions.get(action)["payload"]
        bridge.actions.begin(action, lambda: True, {"revision": payload["revision"]})
        target = orders.workspace(local) / "input" / INPUT.name
        target.write_text(CSV, encoding="utf-8")
        bridge.actions.phase(action, "download_saved", {"sha256": digest(target)})
        return action

    action = asyncio.run(case())
    actual_worker_lock = main.single_worker
    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "STATE", state)
    monkeypatch.setattr(main, "STOP", stop)
    monkeypatch.setattr(main, "single_worker", lambda: actual_worker_lock(state))
    monkeypatch.setattr(main, "Kwork", lambda **_: source)
    monkeypatch.setattr(sys, "argv", ["agency", "market-reconcile", action])
    assert main.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert source.downloads == 0 and source.uploads == 0
    assert result == {"confirmed": True, "state": "confirmed"}
