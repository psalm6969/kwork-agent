import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agency.engine import Agency
from agency.main import scheduler
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor, digest
from agency.platform import (MarketplaceAttachment, MarketplaceDetails, MarketplaceRef, MarketplaceTransfer,
                             PlatformError, Project, ProjectPage, Submission)
from agency.store import Store


REF = MarketplaceRef("52", "/track?id=52", "Test order")
SOURCE = MarketplaceAttachment("input", "input.csv")


class OrderSource:
    name = "kwork"
    supports_transfer_evidence = True

    def __init__(self):
        self.brief = "Sales by category"
        self.revision = "first"
        self.transfers = ()
        self.downloads = self.uploads = 0

    async def read_order(self, ref):
        return MarketplaceDetails(ref, self.brief, attachments=(SOURCE,), observed_state="active",
                                  revision=self.revision, transfers=self.transfers)

    async def download_order_attachment(self, ref, item, target, before, *, expected_revision, record_saved):
        before()
        self.downloads += 1
        target.write_text("category,amount\nA,5\n", encoding="utf-8")
        record_saved(digest(target))
        raise PlatformError("Transport interrupted after download")

    async def deliver_order_file(self, ref, artifact, before, *, expected_revision):
        before({"phase": "upload_attempt", "receipts": []})
        self.uploads += 1
        self.transfers = (MarketplaceTransfer("receipt", artifact.name, digest(artifact), "uploaded"),)
        return Submission("unknown", "Transport interrupted during delivery")


def open_order(tmp_path, source):
    store = Store(tmp_path / "orders.sqlite", simulation=True)
    executor = OrderExecutor(tmp_path / "orders", store)
    agency = Agency(store, [source], orders=executor, stop_file=tmp_path / "stop.flag")
    agency.can_release = lambda *_: True
    return store, executor, MarketOrders(agency)


async def import_order(bridge):
    bridge.register_reference("kwork", "order", REF)
    await bridge.refresh_details("kwork", "order", REF.key)
    return await bridge.import_order("kwork", REF.key, {"kind": "sales_summary", "source": SOURCE.name})


def test_change_after_approval_blocks_delivery_even_while_active(tmp_path):
    async def case():
        source = OrderSource()
        store, executor, bridge = open_order(tmp_path, source)
        local = await import_order(bridge)
        (executor.workspace(local) / "input" / SOURCE.name).write_text("category,amount\nA,5\n", encoding="utf-8")
        assert executor.run(local).status == "qa_passed"
        identity = await bridge.stage_fresh_delivery("kwork", REF.key)
        assert bridge.actions.decide(identity, True, 7)
        store.update(mode="semi_auto", mvp_verified=True)
        source.brief = "Only December sales"
        with pytest.raises(PlatformError):
            await bridge.execute_approved(identity)
        assert bridge.actions.get(identity)["state"] == "stale"
        assert store.query("SELECT status FROM orders WHERE id=?", (local,)) == [{"status": "revision_required"}]
        assert not source.uploads
    asyncio.run(case())


def test_transfer_recovery_uses_proof_without_repeating_operation(tmp_path):
    async def case():
        source = OrderSource()
        store, executor, bridge = open_order(tmp_path, source)
        local = await import_order(bridge)
        store.update(mode="semi_auto", mvp_verified=True)
        download = bridge.stage_download("kwork", REF.key, SOURCE.key)
        assert bridge.actions.decide(download, True, 7)
        with pytest.raises(PlatformError):
            await bridge.execute_approved(download)
        store, executor, bridge = open_order(tmp_path, source)
        store.recover()
        assert bridge.actions.get(download)["state"] == "unknown"
        with pytest.raises(PermissionError):
            await bridge.execute_approved(download)
        assert await bridge.reconcile_action(download)
        assert source.downloads == 1

        assert executor.run(local).status == "qa_passed"
        issue = await bridge.stage_fresh_delivery("kwork", REF.key)
        assert bridge.actions.decide(issue, True, 7)
        assert (await bridge.execute_approved(issue)).state == "unknown"
        store, executor, bridge = open_order(tmp_path, source)
        store.recover()
        with pytest.raises(PermissionError):
            await bridge.execute_approved(issue)
        assert not await bridge.reconcile_action(issue)
        assert store.query("SELECT phase FROM action_phases WHERE id=? ORDER BY phase", (issue,)) == [
            {"phase": "upload_attempt"}, {"phase": "upload_confirmed"}]
        uploaded = source.transfers[0]
        source.transfers = (MarketplaceTransfer(uploaded.key, uploaded.name, "0" * 64, "submitted"),)
        assert not await bridge.reconcile_action(issue)
        source.transfers = (MarketplaceTransfer(uploaded.key, uploaded.name, uploaded.sha256, "submitted"),)
        assert await bridge.reconcile_action(issue)
        assert not await bridge.reconcile_action(issue)
        assert source.uploads == 1 and bridge.actions.get(issue)["state"] == "confirmed"
    asyncio.run(case())


def test_finance_partial_commission_final_and_refund_are_idempotent(tmp_path):
    store = Store(tmp_path / "finance.sqlite")
    bridge = MarketOrders(Agency(store, []))
    bridge.register_reference("kwork", "order", REF)
    part = ("income-1", "income", 25000)
    fee = ("fee-1", "commission", 10000)

    def observe(*events, **terms):
        return store.observe_market_finance("kwork", REF.key, expected=None, events=events, **terms)

    assert store.observe_market_finance("kwork", REF.key, expected=100000, expected_commission=10000,
                                        events=(part,)) == "partial"
    assert observe(part, fee) == "partial"
    assert observe(("income-2", "income", 75000)) == "confirmed"
    assert observe(part, fee) == "confirmed"
    assert store.query("SELECT gross_kopecks,expected_net_kopecks,net_kopecks FROM market_settlements") == [
        {"gross_kopecks": 100000, "expected_net_kopecks": 90000, "net_kopecks": 90000}]
    assert observe(("refund", "refund", 90000)) == "refunded"
    assert store.query("SELECT count(*) AS n FROM market_finance") == [{"n": 4}]


def test_scout_timeout_leaves_order_work_and_notifications_running(tmp_path, monkeypatch):
    store = Store(tmp_path / "scheduler.sqlite", simulation=True)
    agency = Agency(store, [], stop_file=tmp_path / "stop.flag", external_writes=False)
    milestones = []
    time = [100.0]
    monkeypatch.setattr("agency.resilience.monotonic", lambda: time[0])

    async def sleep(seconds):
        time[0] += seconds

    async def process():
        milestones.append("order")

    async def scout():
        milestones.append("scout failed")
        raise asyncio.TimeoutError()

    async def notify():
        milestones.append("telegram")
        if milestones.count("telegram") == 2:
            agency.stop()

    monkeypatch.setattr("agency.main.asyncio.sleep", sleep)
    agency.process_batch = process
    agency.scan = scout
    agency.send_one = AsyncMock()
    asyncio.run(scheduler(agency, SimpleNamespace(notifications=notify)))
    assert milestones == ["order", "scout failed", "telegram", "order", "telegram"]


@pytest.mark.parametrize("rubrics", ["all","favorites"])
def test_scout_default_window_recovers_viewed_project_and_marks_depth_cap(tmp_path,rubrics):
    class Source:
        name = "kwork"
        scan_scope = "verified-pagination"
        supports_scout_filters = True
        calls = []

        @asynccontextmanager
        async def scout_session(self, *, rubrics, show):
            async def fetch(cursor, *, order):
                self.calls.append((rubrics, show))
                page = int(cursor or 1)
                key = "owned-reviewed" if page == 7 and show == "all" else str(page)
                return ProjectPage((Project("kwork", key, "https://kwork.ru/projects/1", "Excel", budget_max=900),),
                                   str(page + 1), order="feed")
            yield fetch

    store = Store(tmp_path / "scout.sqlite", simulation=True)
    assert store.settings()["scout_depth"] == 10 and store.settings()["scout_rubrics"]=="all"
    if rubrics=="favorites":
        store.update(scout_rubrics=rubrics)
    source = Source()
    agency = Agency(store, [source], external_writes=False)
    assert asyncio.run(agency.scan()) == (10, 10)
    assert asyncio.run(agency.scan()) == (10, 10)
    assert source.calls == [(rubrics, "all")] * 10 + [(rubrics, "new")] * 10
    store.write("UPDATE scout_walks SET started_at=? WHERE scope LIKE '%/all'",
                ((datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat(),))
    assert asyncio.run(agency.scan()) == (10, 10)
    assert agency.last_scout_report.ends["kwork"] == "depth"
    assert store.query("SELECT id FROM projects WHERE id='owned-reviewed'")
    assert "11" not in {row["id"] for row in store.query("SELECT id FROM projects")}

def test_browser_stops_submit_if_brief_changes_during_upload(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    from agency import kwork_exchange
    from agency.kwork import Kwork
    from agency.platform import order_revision
    from stage0_kwork_read import open_page

    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")

    html = """
    <main data-order-id="52" data-order-state="active">
      <p data-order-brief>Original brief</p>
      <form><input type="file"><button type="button">Сдать заказ</button></form>
      <script>
      document.querySelector('input').onchange = () => {
        document.querySelector('[data-order-brief]').textContent = 'Changed brief';
      };
      </script>
    </main>"""

    def intercepted(page, path):
        page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        open_page(page, path)

    monkeypatch.setattr(kwork_exchange, "open_page", intercepted)
    artifact = tmp_path / "result.csv"
    artifact.write_text("category,amount\nA,5\n")
    source = Kwork(tmp_path, browser="chromium", permit=lambda op: True)
    phases = []

    with pytest.raises(PlatformError):
        asyncio.run(source.deliver_order_file(REF, artifact, phases.append, expected_revision=order_revision("Original brief", ())))
    assert phases == [{"phase": "upload_attempt", "receipts": []}]


def test_recover_keeps_executing_transfer_unknown_without_evidence(tmp_path):
    async def case():
        source = OrderSource()
        store, executor, bridge = open_order(tmp_path, source)
        local = await import_order(bridge)
        identity = bridge.stage_download("kwork", REF.key, SOURCE.key)
        assert bridge.actions.decide(identity, True, 7)
        bridge.actions.begin(identity, lambda: True, {"revision": bridge.actions.get(identity)["payload"]["revision"]})
        (executor.workspace(local) / "input" / SOURCE.name).write_text("unverified")
        reopened, _, recovered = open_order(tmp_path, source)
        reopened.recover()
        assert recovered.actions.get(identity)["state"] == "unknown"
        assert not await recovered.reconcile_action(identity)
        with pytest.raises(PermissionError):
            await recovered.execute_approved(identity)
        assert source.downloads == 0
    asyncio.run(case())

def test_download_reported_as_success_without_local_bytes_is_unknown(tmp_path):
    class MissingFile(OrderSource):
        async def download_order_attachment(self, ref, item, target, before, **options):
            before()
            return Submission("confirmed", "Uncorroborated result")

    async def case():
        store, _, bridge = open_order(tmp_path, MissingFile())
        await import_order(bridge)
        store.update(mode="semi_auto", mvp_verified=True)
        identity = bridge.stage_download("kwork", REF.key, SOURCE.key)
        assert bridge.actions.decide(identity, True, 7)
        assert (await bridge.execute_approved(identity)).state == "unknown"
        assert bridge.actions.get(identity)["state"] == "unknown"
        assert not await bridge.reconcile_action(identity)
    asyncio.run(case())


def test_real_browser_holds_automatic_delivery_without_server_revision_check(tmp_path, monkeypatch):
    from agency.kwork import Kwork

    store = Store(tmp_path / "orders.sqlite")
    store.update(mode="full_auto", mvp_verified=True)
    adapter = Kwork(tmp_path, permit=lambda _: True)
    blocked = AsyncMock(side_effect=AssertionError("Browser must stay closed"))
    monkeypatch.setattr(adapter, "read_order", blocked)
    agency = Agency(store, [adapter], stop_file=tmp_path / "stop.flag")
    agency.can_release = lambda *_: True
    bridge = MarketOrders(agency)
    identity = bridge.actions.request("kwork", "delivery", REF.key, {"section": "order", "revision": "example"})

    assert not asyncio.run(bridge._automatic_action(identity))
    assert bridge.actions.get(identity)["state"] == "pending"
    assert not store.query("SELECT 1 FROM action_mandates WHERE id=?", (identity,))
    assert store.query("SELECT phase FROM action_phases WHERE id=?", (identity,)) == [{"phase": "automatic_delivery_held"}]
    assert bridge.actions.authorize_full_auto(identity)
    with pytest.raises(PermissionError):
        asyncio.run(bridge.execute_approved(identity))
    blocked.assert_not_awaited()


def test_commission_receipt_does_not_create_an_agreed_net_amount(tmp_path):
    store = Store(tmp_path / "orders.sqlite")
    bridge = MarketOrders(Agency(store, []))
    bridge.register_reference("kwork", "order", REF)
    receipts = (("credit", "income", 100000), ("withholding", "commission", 99000))
    assert store.observe_market_finance("kwork", REF.key, expected=100000, events=receipts) == "partial"
    assert store.query("SELECT expected_net_kopecks,net_kopecks FROM market_settlements") == [
        {"expected_net_kopecks": None, "net_kopecks": 1000}]
    assert store.observe_market_finance("kwork", REF.key, expected=None, expected_net=1000, events=receipts) == "confirmed"
    assert store.query("SELECT count(*) AS n FROM market_finance") == [{"n": 2}]


def test_reconcile_cli_waits_for_exclusive_worker_lease_and_recovers_only_one_attempt(tmp_path, monkeypatch, capsys):
    import subprocess
    import sys

    from agency import main

    state = tmp_path / "state"
    source = OrderSource()
    store = Store(state / "agency.sqlite3", simulation=True)
    orders = OrderExecutor(tmp_path / "orders", store)
    bridge = MarketOrders(Agency(store, [source], orders=orders))
    local = asyncio.run(import_order(bridge))
    action = bridge.stage_download("kwork", REF.key, SOURCE.key)
    assert bridge.actions.decide(action, True, 7)
    bridge.actions.begin(action, lambda: True, {"revision": bridge.actions.get(action)["payload"]["revision"]})
    target = orders.workspace(local) / "input" / SOURCE.name
    target.write_text("category,amount\nA,5\n", encoding="utf-8")
    bridge.actions.phase(action, "download_saved", {"sha256": digest(target)})
    unrelated = bridge.actions.request("kwork", "message", "999", {"section": "thread", "text": "Fixture"})
    assert bridge.actions.decide(unrelated, True, 7)
    bridge.actions.begin(unrelated, lambda: True)
    actual_lock = main.single_worker
    monkeypatch.setattr(main, "STATE", state)
    monkeypatch.setattr(main, "STOP", state / "stop.flag")
    monkeypatch.setattr(main, "ROOT", tmp_path)
    monkeypatch.setattr(main, "single_worker", lambda: actual_lock(state))
    monkeypatch.setattr(main, "Kwork", lambda **_: source)
    monkeypatch.setattr(sys, "argv", ["agency", "market-reconcile", action])

    code = """from pathlib import Path
import sys
from agency.main import single_worker
with single_worker(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.readline()"""
    with subprocess.Popen([sys.executable, "-B", "-c", code, str(state)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as worker:
        try:
            assert worker.stdout.readline().strip() == "locked"
            assert main.main() == 2
            assert bridge.actions.get(action)["state"] == "executing"
            assert bridge.actions.get(unrelated)["state"] == "executing"
        finally:
            worker.communicate("release\n", timeout=10)
    capsys.readouterr()
    assert main.main() == 0
    assert '"confirmed": true' in capsys.readouterr().out
    assert bridge.actions.get(action)["state"] == "confirmed"
    assert bridge.actions.get(unrelated)["state"] == "executing"
    assert main.main() == 0
    assert '"confirmed": false' in capsys.readouterr().out
    assert source.downloads == source.uploads == 0
