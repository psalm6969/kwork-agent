import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

from agency.engine import Agency
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor
from agency.platform import MarketplaceAttachment, MarketplaceDetails, MarketplaceMessage, MarketplaceRef, MarketplaceTransfer, Submission
from agency.store import Store


def test_full_auto_order_revision_and_receipt_at_zero_connects(tmp_path):
    ref = MarketplaceRef("52", "/track?id=52", "Сводка продаж")
    source = MarketplaceAttachment("source", "input.csv")
    uploads = []

    class Fixture:
        name = "kwork"
        state = "active"
        revision = "first"
        payments = ()
        delivery_revision_atomic = supports_transfer_evidence = supports_delivery_snapshot = True

        async def list_orders(self):
            return [ref]

        async def read_order(self, target):
            assert target.key == ref.key
            return MarketplaceDetails(ref, "Сводка продаж по сумме и категории в CSV", (), (source,),
                                      self.state, 100000, self.payments, None, self.revision)

        async def download_order_attachment(self, target, attachment, path, before, *, expected_revision, record_saved):
            assert target.key == ref.key and attachment == source
            before()
            path.write_text(f"category,amount\nA,{10 if self.revision == 'first' else 11}\n", encoding="utf-8")
            from agency.orders import digest
            assert expected_revision
            record_saved(digest(path))
            return Submission("confirmed", "Fixture attachment")

        async def deliver_order_file(self, target, path, before, *, expected_revision, expected_sha256):
            from agency.orders import digest
            assert expected_revision and digest(path) == expected_sha256
            before({"receipts": [str(i+1) for i in range(len(uploads))]})
            before()
            uploads.append(path.read_text(encoding="utf-8-sig"))
            self.state = "submitted"
            return Submission("confirmed", "Fixture delivery", transfer=MarketplaceTransfer(
                str(len(uploads)), path.name, expected_sha256, "submitted"))

    async def check():
        store = Store(tmp_path / "db")
        store.update(mode="full_auto", mvp_verified=True, cold_start=True, max_active_orders=1)
        store.confirm_kwork_connects(0, (date.today() + timedelta(days=30)).isoformat(), source="fixture")
        adapter = Fixture()
        executor = OrderExecutor(tmp_path / "orders", store)
        agency = Agency(store, [adapter], orders=executor)
        agency.can_release = lambda _, capability: capability in {
            "download_order_attachment", "upload_order_file", "deliver_order_file"}
        bridge = MarketOrders(agency)
        for revision in ("first", "second"):
            if revision == "second":
                adapter.state = "changes_requested"
                adapter.revision = revision
            await bridge.full_auto_cycle()
            await bridge.full_auto_cycle()
            assert await agency.process_one({"order"})
            await bridge.full_auto_cycle()
            await bridge.full_auto_cycle()
        assert len(uploads) == 2 and ",1000" in uploads[0] and ",1100" in uploads[1]
        assert store.query("SELECT count(*) AS n FROM action_mandates") == [{"n": 4}]
        assert store.kwork_connects_available() == 0
        adapter.state = "accepted"
        await bridge.full_auto_cycle()
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "unknown"}]
        adapter.payments = (("receipt", "income", 100000),)
        await bridge.full_auto_cycle()
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "confirmed"}]
        assert store.query("SELECT kind,amount_kopecks FROM market_finance") == [{"kind": "income", "amount_kopecks": 100000}]
    asyncio.run(check())


def test_production_project_route_and_qa(tmp_path):
    import json
    from agency.codex import CodexResult
    from agency.intelligent import IntelligentOrders
    from agency.project_runtime import pack
    from agency.project_qa import PLAN
    from agency.wasm import PythonGuest
    from agency.assessment import execution_spec, supports_offer

    messages=[]
    received=[]
    class Offline:
        async def run(self, task, prompt, schema):
            if "confirmed_terms" in schema["properties"]:
                answer=dict(requirements_changed=True,confirmed_terms=["Cube instead of square"],
                            questions=["PDF?"] if "PDF?" in prompt else [],proposed_changes=[],draft_answer="")
            elif "blockers" in schema["properties"]:
                answer=dict(ready=True,blockers=[],message="")
            elif schema == PLAN:
                received.append(("QA","Cube instead" in prompt))
                answer = dict(uncertainties=[], cases=[
                    dict(criterion="square", entry="main.py", arguments=[str(n)], stdin="",
                         expected_json=json.dumps({"square": n**(3 if "Cube instead" in prompt else 2)})) for n in (0, -3, 8)])
            else:
                received.append(("Developer","Cube instead" in prompt))
                power=3 if "Cube instead" in prompt else 2
                answer = dict(summary="square", limitations="", commands=[
                    dict(argv=["python", "main.py", "4"], stdin="")],
                    edits=[dict(path="main.py", delete=False,
                                text=f"import sys,json\nprint(json.dumps(dict(square=int(sys.argv[1])**{power})))")])
            return CodexResult(answer, "offline", "low", 0, {})

    ref = MarketplaceRef("79", "/track?id=79", "Python")
    source = MarketplaceAttachment("src", "client.zip")
    brief = "Fix Python CLI main.py. Square argv[1]. Return JSON with keys square."

    class Adapter:
        name = "kwork"

        async def read_order(self, target):
            return MarketplaceDetails(target, brief, messages=tuple(messages), attachments=(source,), observed_state="active")

        async def download_order_attachment(self, target, item, path, before):
            before()
            path.write_bytes(pack({"main.py": "print(0)"}))
            return Submission("confirmed", "fixture")

    async def check():
        store = Store(tmp_path / "local.db")
        store.update(mode="full_auto", mvp_verified=True)
        orders = OrderExecutor(tmp_path / "orders", store)
        worker = IntelligentOrders(orders, Offline(), None, tmp_path / "library", full_auto=True)
        agency = Agency(store, [Adapter()], orders=orders, intelligent=worker, stop_file=tmp_path / "stop.flag")
        agency.can_release = lambda *args: True
        bridge = MarketOrders(agency)
        bridge.register_reference("kwork", "order", ref)
        assert (await bridge.advance("kwork", ref.key))["state"] == "scope_review"
        assert not supports_offer(agency, brief)
        agency.container_ready = True
        assert execution_spec(agency, brief, ["client.zip"])["kind"] == "technical_project"
        agency.container_ready = False
        worker.guest = PythonGuest()
        assert supports_offer(agency, brief)
        assert not supports_offer(agency, "Python Django")
        assert execution_spec(agency, "Отчёт Excel", ["a.csv", "b.csv"])["kind"] == "intelligent"
        assert not execution_spec(agency, brief, ["../bad.zip"])
        pending = await bridge.advance("kwork", ref.key)
        assert await bridge._automatic_action(pending["actions"][0])
        assert (await bridge.advance("kwork", ref.key))["state"] == "queued"
        assert await agency.process_batch()
        assert orders.verified_delivery(pending["order"]).name == "project.zip"
        first=await bridge.advance("kwork",ref.key)
        assert first["state"]=="approval_required"
        messages.append(MarketplaceMessage("m1","Cube instead of square. Keep key square.","inbound"))
        for idx in (1,2):
            if idx==2:
                messages.append(MarketplaceMessage("m2","Can we add PDF?","inbound"))
            changed=await bridge.advance("kwork",ref.key)
            assert changed["order"]!=pending["order"]
            assert bridge.actions.get(first["action"])["state"]=="stale"
            assert await bridge._automatic_action(changed["actions"][0])
            assert (await bridge.advance("kwork",ref.key))["state"]=="queued"
            await agency.process_batch()
            if idx==1:
                assert orders.verified_delivery(changed["order"]).name=="project.zip"
                assert received==[("QA",False),("Developer",False),("QA",True),("Developer",True)]
            else:
                assert len(received)==4
                assert store.query("SELECT status FROM orders WHERE id=?",(changed["order"],))[0]["status"]=="needs_review"
    asyncio.run(check())


def test_production_scheduler_parallel_orders(tmp_path, monkeypatch):
    from threading import Barrier, get_ident
    from agency.main import scheduler
    from agency.orders import JOBS

    store = Store(tmp_path / "scheduler.db")
    store.update(mode="full_auto", mvp_verified=True, cold_start=True, max_active_orders=2)
    orders = OrderExecutor(tmp_path / "orders", store)
    agency = Agency(store, [], orders=orders, stop_file=tmp_path / "stop.flag", external_writes=False)
    transform, filename, ext = JOBS["sales_summary"]
    both_running, threads = Barrier(2, timeout=5), set()

    def synchronized(source, out):
        threads.add(get_ident())
        both_running.wait()
        return transform(source, out)

    monkeypatch.setitem(JOBS, "sales_summary", (synchronized, filename, ext))
    for oid in ("first", "second"):
        home = orders.create(oid, "CSV", {"kind": "sales_summary", "source": "input.csv"})
        (home / "input/input.csv").write_text(f"category,amount\n{oid},12\n", encoding="utf8")
        assert agency.enqueue_order(oid)

    async def end_tick(seconds):
        agency.stop()
    monkeypatch.setattr("agency.main.asyncio.sleep", end_tick)
    asyncio.run(scheduler(agency))
    assert len(threads) == 2
    assert store.query("SELECT state,attempts FROM tasks ORDER BY id") == [{"state": "done", "attempts": 1}] * 2
    for oid in ("first", "second"):
        assert oid in orders.verified_delivery(oid).read_text(encoding="utf-8-sig")


def test_delivery_acceptance_requires_unique_evidence_and_recovery(tmp_path, monkeypatch):
    import pytest
    from agency.kwork import Kwork
    from agency.platform import MarketplaceTransfer
    from agency.orders import digest

    async def check():
        store = Store(tmp_path / "db")
        store.update(mode="semi_auto", mvp_verified=True)
        adapter = Kwork(tmp_path, permit=lambda _: True)
        orders = OrderExecutor(tmp_path / "orders", store)
        agency = Agency(store, [adapter], orders=orders, stop_file=tmp_path / "stop")
        bridge = MarketOrders(agency)
        ref = MarketplaceRef("52", "/track?id=52", "order")
        bridge.register_reference("kwork", "order", ref)
        attempts = []

        async def read(target):
            return MarketplaceDetails(target, "CSV", attachments=(MarketplaceAttachment("in", "a.csv"),),
                                      observed_state="active", revision="r1")

        async def deliver(target, file, before, *, expected_revision, expected_sha256):
            assert digest(file) == expected_sha256
            before({"phase": "upload_attempt", "receipts": ["old"]})
            before({"phase": "submit_attempt"})
            attempts.append(MarketplaceTransfer("fresh", file.name, expected_sha256, "submitted"))
            return Submission("confirmed", "Only a page label")

        monkeypatch.setattr(adapter, "read_order", read)
        monkeypatch.setattr(adapter, "deliver_order_file", deliver)
        await bridge.refresh_details("kwork", "order", "52")
        oid = await bridge.import_order("kwork", "52", {"kind": "sales_summary", "source": "a.csv"})
        (orders.workspace(oid) / "input/a.csv").write_text("category,amount\nA,4\n", encoding="utf8")
        assert orders.run(oid).status == "qa_passed"
        action = bridge.stage_delivery("kwork", "52")
        assert bridge.actions.decide(action, True, 7)
        assert (await bridge.execute_approved(action, acceptance=True)).state == "unknown"
        assert not agency.can_release("kwork", "deliver_order_file")
        store.recover()
        with pytest.raises(PermissionError):
            await bridge.execute_approved(action, acceptance=True)
        from dataclasses import replace
        base = replace(await read(ref), transfers=tuple(attempts))
        for wrong in (replace(base, ref=MarketplaceRef("53", "/track?id=53", "wrong")),
                      replace(base, revision="r2"), replace(base, transfers=tuple(attempts * 2)),
                      replace(base, transfers=(replace(attempts[0], key="old"),))):
            assert not await bridge.reconcile_action(action, details=wrong)
        assert await bridge.reconcile_action(action, details=base)
        assert not await bridge.reconcile_action(action, details=base)
        assert store.query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"] == "delivered"
        payload = dict(bridge.actions.get(action)["payload"], qa_sha256="new")
        duplicate = bridge.actions.request("kwork", "delivery", "52", payload)
        assert bridge.actions.decide(duplicate, True, 7)
        with pytest.raises(PermissionError):
            bridge.actions.begin(duplicate, lambda: True)
        assert len(attempts) == 1
    asyncio.run(check())


def test_delivery_chromium_bound_receipt(tmp_path, monkeypatch):
    from pathlib import Path
    import pytest
    from playwright.sync_api import sync_playwright
    from agency import kwork_exchange
    from agency.kwork import Kwork
    from agency.platform import order_revision
    from agency.orders import digest
    from stage0_kwork_read import open_page

    with sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Requires local Chromium")
    file = tmp_path / "result.csv"
    file.write_bytes(b"verified")
    checksum = digest(file)
    ref = MarketplaceRef("52", "/track?id=52", "test")
    html = """<main data-order-id="52" data-order-state="active" data-order-revision="r1">
    <p data-order-brief>CSV</p><form><input type="file"><button type="button">Сдать заказ</button></form>
    <script>
    document.querySelector("button").onclick = async () => {
      const file = document.querySelector("input").files[0];
      const hash = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
      const receipt = document.createElement("p");
      receipt.dataset.transferId = "t1";
      receipt.dataset.transferState = "submitted";
      receipt.dataset.fileName = file.name;
      receipt.dataset.fileSha256 = Array.from(new Uint8Array(hash), x => x.toString(16).padStart(2,"0")).join("");
      receipt.textContent = "Заказ отправлен на проверку";
      document.querySelector("main").append(receipt);
    };
    </script></main>"""

    def local(page, path):
        page.context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        open_page(page, path)

    monkeypatch.setattr(kwork_exchange, "open_page", local)
    adapter = Kwork(tmp_path, browser="chromium", permit=lambda op: True)
    phases = []
    result = asyncio.run(adapter.deliver_order_file(ref, file, phases.append,
                         expected_revision=order_revision("CSV", (), "r1"), expected_sha256=checksum))
    assert [p["phase"] for p in phases] == ["upload_attempt", "submit_attempt"]
    assert result.state == "confirmed" and result.transfer.sha256 == checksum and result.transfer.key == "t1"
