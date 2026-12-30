"""Offline selection and customer isolation. No CLI processes or external services."""
import asyncio
from datetime import datetime, timedelta, timezone

from agency.codex import CodexResult, CodexLimitError
from agency.sandbox import SandboxRun, OFFERS
from agency.engine import fingerprint
from agency.materials import Material
from agency.assessment import economics


class OfflineModel:
    def __init__(self, accept=(), pause=False):
        self.calls = []
        self.accept = accept
        self.pause = pause

    def analysis_version(self):
        return "offline-test"

    async def analyze(self, payload):
        self.calls.append("analyze")
        if self.pause:
            raise CodexLimitError("quota", launched=False)
        assert all("WASI" in p["executor"] and p["economics"]["fee_pct"] == 10 for p in payload)
        return CodexResult({"projects": [row(p["project_id"]) for p in payload]}, "offline", "low", 0, {})

    async def run(self, task, prompt, schema):
        assert "buyer_checks" not in prompt and "reviews" not in schema["properties"]
        if "ready" in schema["properties"]:
            self.calls.append("confirm")
            assert "Материалы к заказу" in prompt
            data = {"ready": True, "blockers": [], "message": "Условия понятны."}
        else:
            self.calls.append("questions")
            data = dict(questions=["Подтвердите объём?"], draft_answer="Проверю структуру.", requirements_changed=False)
        return CodexResult(data, "offline", "low", 0, {})


def row(key):
    return dict(project_id=key, score=90, reason="offline", actions=[],
                draft=dict(price=1000, days=2, title="Подготовлю отчёт",
                           body="Подготовлю проверяемый результат по вашим исходным данным. " * 3))


def batch(path, model, keys=None):
    return SandboxRun.marketplace(path, keys, model=model, guest=object())


def test_proposal_then_negotiation_without_obligation(tmp_path):
    m = OfflineModel()
    run = batch(tmp_path, m, ["29", "30", "31"])
    db = run.store
    db.update(daily_ai=0, runtime_daily_ai=0, min_score=100)
    result = asyncio.run(run.run_market(steps=3))
    assert m.calls == ["analyze"]
    assert list(result["buyers"].values()).count("negotiating")==2
    assert not db.query("SELECT 1 FROM orders") and not db.query("SELECT 1 FROM sandbox_agreements")
    assert result["free_connects"] == 1
    assert db.query("SELECT DISTINCT score FROM project_analysis") == [{"score":90}]
    run = batch(tmp_path, m)
    result = asyncio.run(run.run_market(steps=1))
    assert list(result["buyers"].values()).count("queued")==2
    assert len(db.query("SELECT * FROM sandbox_agreements")) == 2
    assert len(db.query("SELECT * FROM sandbox_dialog WHERE event_key LIKE '%/buyer-decision'")) == 2
    assert len(db.query("SELECT * FROM sandbox_receipts")) == 2
    assert len(run.buyers)==3 and not db.query("SELECT 1 FROM finance")
    assert m.calls == ["analyze","questions","confirm","questions","confirm"]


def test_saved_analysis_without_pm(tmp_path):
    m = OfflineModel()
    run = batch(tmp_path, m)
    for card in asyncio.run(run.market.scan()):
        item = row("sandbox/" + card.id)
        item["draft"]["days"]=5
        item["score"]=65
        # A pre-change assessment has no offer yet. Keep its original score and terms.
        import json
        from agency.store import now
        run.store.write("INSERT INTO project_analysis VALUES(?,?,?,?,?,?)",
                        (card.platform, card.id, fingerprint(card,m.analysis_version()), item["score"], json.dumps(item), now()))
    result = asyncio.run(run.run_market(steps=3))
    assert not m.calls
    assert len(run.store.query("SELECT * FROM tasks WHERE state='done'")) == 2
    assert len(run.store.query("SELECT * FROM offers WHERE days=5"))==6
    assert result["free_connects"] == 3


def test_quota_and_restart_preserve_queue(tmp_path):
    m = OfflineModel(pause=True)
    run = batch(tmp_path,m,["29","31"])
    result = asyncio.run(run.run_market(wait_quota=False))
    assert result["waiting_quota"] and set(result["buyers"].values()) == {"analyzing"}
    restarted = batch(tmp_path,m)
    assert asyncio.run(restarted.run_market(wait_quota=False))["waiting_quota"]
    assert {p.id for p in asyncio.run(restarted.market.scan())} == {"29","31"}
    assert m.calls == ["analyze"]
    assert restarted.store.query("SELECT state FROM tasks") == [{"state":"pending"}]
    m.pause = False
    restarted.store.update(ai_paused_until="")
    restarted.store.write("UPDATE tasks SET available_at='2000-01-01'")
    assert set(asyncio.run(restarted.run_market(steps=2))["buyers"].values()) == {"negotiating"}
    assert m.calls == ["analyze","analyze"]


def virtual_quota_clock(monkeypatch):
    from agency import engine, sandbox, store, resilience

    class Clock(datetime):
        point = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.point.astimezone(tz) if tz else cls.point.replace(tzinfo=None)

    for module in (engine, sandbox, store):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(resilience, "monotonic", lambda: Clock.point.timestamp())
    return Clock


def test_marketplace_waits_and_resumes_same_queue(tmp_path, monkeypatch):
    clock = virtual_quota_clock(monkeypatch)

    class Model(OfflineModel):
        async def analyze(self, payload):
            self.pause = self.calls.count("analyze") < 2
            return await super().analyze(payload)

        async def run(self, task, prompt, schema):
            if "ready" in schema["properties"] and "confirm-unavailable" not in self.calls:
                self.calls.append("confirm-unavailable")
                raise CodexLimitError("quota unavailable", launched=False)
            return await super().run(task, prompt, schema)

    m = Model()
    run = batch(tmp_path, m, ["31"])
    ids = []
    sleeps = []

    async def sleep(delay):
        assert 0 < delay <= 5
        pending = run.store.query("SELECT id,state FROM tasks WHERE kind='analyze'")
        assert len(pending) == 1
        if "confirm-unavailable" in m.calls:
            assert pending[0]["state"] == "done"
            assert m.calls.count("questions") == 1
            assert not run.store.query("SELECT * FROM sandbox_agreements")
        else:
            assert pending[0]["state"] == "pending"
            assert m.calls.count("analyze") <= 2
        ids.append(pending[0]["id"])
        sleeps.append(delay)
        clock.point += timedelta(seconds=delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    result = asyncio.run(run.run_market(steps=4))
    assert result["buyers"] == {"31": "queued"}
    assert not result["waiting_quota"]
    assert m.calls == ["analyze"] * 3 + ["questions", "confirm-unavailable", "confirm"]
    assert sum(sleeps) >= 1800
    assert run.store.query("SELECT id,state,attempts FROM tasks WHERE kind='analyze'") == [
        {"id": ids[0], "state": "done", "attempts": 3}]
    assert len(set(ids)) == 1
    assert len(run.store.query("SELECT * FROM sandbox_receipts")) == 1


def test_marketplace_stop_during_quota_wait(tmp_path, monkeypatch):
    m = OfflineModel(pause=True)
    run = batch(tmp_path, m, ["31"])

    async def sleep(delay):
        assert 0 < delay <= 5
        run.agency.stop_file.touch()

    monkeypatch.setattr(asyncio, "sleep", sleep)
    result = asyncio.run(run.run_market())
    assert result["halted"] and result["waiting_quota"]
    assert run.agency.stop_file.exists()
    assert m.calls == ["analyze"]
    assert run.store.query("SELECT state,attempts FROM tasks") == [{"state": "pending", "attempts": 1}]
    assert not run.store.query("SELECT * FROM sandbox_receipts")


def test_scheduler_defers_orders_until_quota_is_known(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agency.codex import Codex
    from agency.engine import Agency
    from agency.main import scheduler
    from agency.orders import OrderExecutor
    from agency.store import Store

    clock = virtual_quota_clock(monkeypatch)
    store = Store(tmp_path / "state.sqlite3")
    orders = OrderExecutor(tmp_path / "orders", store)
    calls, probes, launches = [], [], []

    class Provider(Codex):
        async def check_login(self):
            return True

        async def quota(self):
            probes.append(clock.point)
            if len(probes) <= 2:
                return {}
            return {"subscription_only": True, "limit_reached": False, "quota": {"primary": {"used_percent": 0}}}

        async def _invoke(self, args, **kwargs):
            from pathlib import Path
            launches.append(clock.point)
            Path(args[args.index("--output-last-message") + 1]).write_text('{"ok":true}', encoding="utf8")
            return 0, b"", b""

    provider = Provider(tmp_path / "skills")

    async def execute(oid):
        calls.append(oid)
        result = await provider.run("simple", "fixture", {})
        assert result.data == {"ok": True}
        return orders.result(oid, "qa_passed", None, None, "fixture")

    agency = Agency(store, [], codex=provider, orders=orders,
                    intelligent=SimpleNamespace(run=execute), stop_file=tmp_path / "stop.flag",
                    external_writes=False)
    for oid in ("first", "second"):
        orders.create(oid, "fixture", {"kind": "intelligent"})
        assert agency.enqueue_order(oid)
    ids = [r["id"] for r in store.query("SELECT id FROM tasks ORDER BY id")]
    # Do not involve Scout, browser, backups or Telegram in a queue regression.
    async def idle():
        return False

    monkeypatch.setattr(agency, "scan", idle)
    monkeypatch.setattr(agency, "send_one", idle)
    monkeypatch.setattr(store, "backup", lambda: None)

    async def sleep(delay):
        assert delay == 3
        if not launches:
            assert set(calls) == {"first"}
            assert all(r["state"] == "pending" for r in store.query("SELECT state FROM tasks"))
        elif len(launches) == 2:
            agency.stop_file.touch()
        clock.point += timedelta(seconds=delay)
        assert (clock.point - probes[0]).total_seconds() < 1500

    monkeypatch.setattr(asyncio, "sleep", sleep)
    asyncio.run(scheduler(agency))
    assert calls == ["first", "first", "first", "second"]
    assert len(launches) == 2 and len(probes) == 4
    assert 20 <= (probes[1] - probes[0]).total_seconds() < 60
    assert 20 <= (probes[2] - probes[1]).total_seconds() < 60
    assert store.query("SELECT id,state,attempts FROM tasks ORDER BY id") == [
        {"id": ids[0], "state": "done", "attempts": 3},
        {"id": ids[1], "state": "done", "attempts": 1}]
    assert agency.stop_file.exists()


def test_trial_resumes_queued_order_without_restart(tmp_path, monkeypatch):
    from agency.orders import OrderResult

    clock = virtual_quota_clock(monkeypatch)
    run = batch(tmp_path, OfflineModel(), ["31"])
    assert asyncio.run(run.run_market(steps=4))["buyers"] == {"31": "queued"}
    task = run.store.query("SELECT id FROM tasks WHERE kind='order'")[0]["id"]
    calls = []

    async def execute(oid):
        calls.append(oid)
        if len(calls) == 1:
            run.orders.result(oid, "waiting_quota", None, None, "fixture")
            raise CodexLimitError("quota unavailable", launched=False)
        run.orders.result(oid, "qa_passed", None, None, "fixture")
        return OrderResult(oid, "qa_passed", None, None, "fixture")

    async def sleep(delay):
        assert 0 < delay <= 5
        assert calls == ["31"]
        clock.point += timedelta(seconds=delay)

    monkeypatch.setattr(run.agency.intelligent, "run", execute)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    assert asyncio.run(run.run(steps=1))["stage"] == "qa_passed"
    assert calls == ["31", "31"]
    assert run.store.query("SELECT id,state,attempts FROM tasks WHERE kind='order'") == [
        {"id": task, "state": "done", "attempts": 2}]


def test_private_economics_not_sent(tmp_path):
    m = OfflineModel()
    run = batch(tmp_path,m,["29"])
    card = asyncio.run(run.market.detail("29"))
    data = row("sandbox/29")
    data["score"] = 98
    data["draft"]["body"] += " Наша рентабельность 20%."
    assert economics(run.agency,card,data["draft"])["net_before_labor_kopecks"] == 90000
    run.agency._save_analysis(card, {fingerprint(card)}, data)
    assert not run.store.query("SELECT * FROM offers")
    run.store.update(ai_paused_until=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())
    assert asyncio.run(run.run_market(wait_quota=False))["waiting_quota"]
    assert not m.calls


def test_order_claim_is_scoped(tmp_path):
    run = batch(tmp_path,OfflineModel(),["29","30"])
    for key in ("29","30"):
        run.store.enqueue("order", key, {"order_id": key},10)
    assert run.store.take(["order"],order_id="30")["payload"] == {"order_id":"30"}
    assert run.store.take(["order"],order_id="30") is None
    assert run.store.take(["order"],order_id="29")["payload"] == {"order_id":"29"}

def test_two_distinct_orders_same_revision_and_filename(tmp_path):
    from agency.sandbox import trial_report
    model = OfflineModel({"29", "31"})
    run = batch(tmp_path, model, ["29", "31"])
    asyncio.run(run.run_market(steps=4))
    for case_id, child in run.buyers.items():
        assert child.negotiate(1)
        assert child.agency.enqueue_order(case_id)  # idempotent, still just one pending task per buyer
        assert list((child.orders.workspace(case_id) / "input").iterdir())
    restarted = batch(tmp_path, model)
    assert len(restarted.store.query("SELECT id FROM orders")) == 2
    assert len(restarted.store.query("SELECT 1 FROM tasks WHERE kind='order' AND state='pending'")) == 2
    # Invalid files deliberately exercise the buyer's refusal, never an executor success.
    for case_id, child in restarted.buyers.items():
        path = tmp_path / "bad.xlsx"
        path.write_bytes(case_id.encode())
        verdict = asyncio.run(child.market.submit_delivery(case_id, Material(path.name,path.read_bytes()), 1, lambda: None))
        assert verdict == "customer_rejected"
        assert (tmp_path / "buyer" / f"{case_id}-v1-bad.xlsx").read_bytes() == path.read_bytes()
    report = trial_report(tmp_path)
    assert set(report["buyers"]) == {"29", "31"}
    assert {r["case_id"] for r in report["deliveries"]} == {"29", "31"}
    assert not restarted.store.query("SELECT 1 FROM finance")


def test_economics_ranges_and_unknown_commission(tmp_path):
    from dataclasses import replace
    run = batch(tmp_path, OfflineModel(), ["29"])
    card = asyncio.run(run.market.detail("29"))
    est = dict(hours_low=2, hours_high=4, calls_low=3, calls_high=6, outlook="unviable")
    item = row("sandbox/29")
    item.update(estimate=est, score=99)
    item["draft"]["days"] = 4
    data = economics(run.agency, card, item["draft"], est)
    assert data["net_hourly_kopecks"] == [22500,45000]
    assert "duration" not in data["risks"]
    assert economics(run.agency, replace(card,platform="kwork"), item["draft"], est)["net_hourly_kopecks"] is None
    item["draft"]["days"] = 2
    run.agency._save_analysis(card, {fingerprint(card)}, item)
    assert not run.store.query("SELECT 1 FROM offers")



def test_qa_requires_each_resolution_and_full_workbook(tmp_path):
    from agency.agent_routes import AgentRoutes
    from agency.quality import inspect_artifact
    from agency.intelligent import create_workbook
    path = tmp_path / "output.xlsx"
    create_workbook({"sheets":{"Items":[["item"]]+[[str(i)] for i in range(22)]}}, path)
    issues, sheets = inspect_artifact(path,{})
    assert not issues and len(sheets["Items"]["sample"]) == 23
    assert sheets["Items"]["truncated"] is False

    class Incomplete:
        async def run(self, *args):
            return CodexResult(dict(defects=[], unverified_criteria=[], resolutions=[
                dict(index=0,resolved=True,evidence=""), dict(index=1,resolved=False,evidence="unknown"),
                dict(index=2,resolved=True,evidence="Sheet Items has 22 rows")]), "offline","low",0,{})

    result=asyncio.run(AgentRoutes(Incomplete()).review("brief",{"uncertainties":["a","b","c","d"]},{},sheets))
    assert result["unverified_criteria"] == ["a","b","d"]


def test_unresolved_customer_does_not_block_other_order(tmp_path):
    class Mixed(OfflineModel):
        async def run(self, task, prompt, schema):
            if "ready" in schema["properties"] and "directory.json" in prompt and "customer_sample" not in prompt:
                return CodexResult(dict(ready=False,blockers=["Missing data"],message="Пришлите образец?"),
                                   "offline","low",0,{})
            return await super().run(task,prompt,schema)

    m=Mixed()
    run=batch(tmp_path,m,["29","31"])
    assert asyncio.run(run.run_market(steps=4))["buyers"] == {"29":"queued","31":"awaiting_sample"}
    assert run.store.query("SELECT id FROM orders")==[{"id":"29"}]
    restarted=batch(tmp_path,m)
    asyncio.run(restarted.buyers["31"].step())
    assert restarted.buyers["31"].market.state()["stage"]=="queued"
    assert len(run.store.query("SELECT * FROM sandbox_agreements"))==2
    assert len(run.store.query("SELECT * FROM sandbox_receipts"))==2
    assert restarted.market.free_connects()==1


def test_reconciliation_counts_changed_rows_and_duplicates():
    from agency.quality import reconcile_tables
    import json
    source = {"items.json": {"content": json.dumps({"groups": [{"region":"nw","items":[
        {"id":5,"open":True},{"id":8,"open":False},{"id":6,"open":True}
    ]}]})}}
    sheet={"View":{"sample":[["region","id"],["nw",5],["nw",6]],"truncated":False}}
    def by_filter():
        return next(row for row in reconcile_tables(source,sheet)[0]["comparisons"] if row["condition"]=={"open": True})
    assert by_filter()["absent_from_output"] == by_filter()["extra_or_changed"] == 0
    sheet["View"]["sample"][-1][-1] = 5
    assert by_filter()["absent_from_output"] == by_filter()["extra_or_changed"] == 1
    sheet["View"]["truncated"]=True
    assert not reconcile_tables(source,sheet)


def test_rejection_preserves_other_offer(tmp_path):
    class Slow(OfflineModel):
        async def analyze(self,payload):
            result=await super().analyze(payload)
            for item in result.data["projects"]:
                if item["project_id"] == "sandbox/29":
                    item["draft"]["days"]=7
            return result
    m=Slow()
    run=batch(tmp_path,m,["29","31"])
    assert asyncio.run(run.run_market(steps=3))["buyers"] == {"29":"offer_rejected","31":"negotiating"}
    assert asyncio.run(run.run_market(steps=1))["buyers"] == {"29":"offer_rejected","31":"queued"}
    assert run.market.free_connects()==1
    assert not run.store.query("SELECT * FROM sandbox_agreements WHERE case_id='29'")


def test_full_attachment_before_commitment_and_digest_guard(tmp_path):
    import pytest
    from agency.orders import OrderError
    from agency.sandbox_commercial import materials
    class AwaitFile(OfflineModel):
        async def run(self, task, prompt, schema):
            if "ready" in schema["properties"] and "full_file_profile" not in prompt:
                return CodexResult(dict(ready=False,blockers=["file"],message="Приложите файл?"),"offline","low",0,{})
            return await super().run(task,prompt,schema)
    m=AwaitFile()
    run=batch(tmp_path,m,["29"])
    assert asyncio.run(run.run_market(steps=4))["buyers"] == {"29":"awaiting_sample"}
    assert not run.store.query("SELECT * FROM sandbox_agreements")
    reopened=batch(tmp_path,m)
    asyncio.run(reopened.buyers["29"].step())
    assert reopened.market.state()["stage"] == "queued"
    assert len(run.store.query("SELECT * FROM sandbox_receipts"))==1
    reopened.market.check_preflight("stock.xlsx", materials("29")["stock.xlsx"])
    with pytest.raises(OrderError):
        reopened.market.check_preflight("stock.xlsx", b"changed")


def test_preflight_no_false_unique_key():
    from openpyxl import Workbook
    from agency.sandbox import SandboxMarketplace
    sheet=Workbook().active
    sheet.append(["code","version"])
    sheet.append([" a ",1])
    sheet.append(["A",1])
    assert SandboxMarketplace.sheet_profile(sheet)["unique_column_sets_after_trim_upper"] == []

def test_disputed_file_review_bounded_and_can_refuse(tmp_path):
    class Dispute(OfflineModel):
        async def run(self, task, prompt, schema):
            if "ready" in schema["properties"]:
                self.calls.append(task)
                return CodexResult(dict(ready=False,blockers=["scope"],message="Уточните объём?"),"offline","low",0,{})
            return await super().run(task,prompt,schema)
    m=Dispute()
    run=batch(tmp_path,m,["29"])
    assert asyncio.run(run.run_market(steps=8))["buyers"] == {"29":"terms_unresolved"}
    assert m.calls.count("execution")==1
    assert not run.store.query("SELECT * FROM sandbox_agreements")
    assert asyncio.run(batch(tmp_path,m).run_market(steps=2))["buyers"] == {"29":"terms_unresolved"}
    assert m.calls.count("execution")==1


def test_large_literal_workbook_and_independent_comparison():
    from io import BytesIO
    import pytest
    from agency.materials import Material
    from agency.intelligent import create_workbook
    from agency.quality import workbook_values, compare_calculation
    from agency.wasm import GuestError
    rows=[["item","units"]]+[[f"x{n}",n] for n in range(6500)]
    stream=BytesIO()
    create_workbook({"sheets":{"Table":rows}},stream)
    from agency.quality import package_evidence
    source=Material("report.xlsx",stream.getvalue())
    assert package_evidence(source)["xml_cell_types"]["inlineStr"]==6502
    data=workbook_values(source)
    check=compare_calculation({"Table":rows},data)["Table"]
    assert check["order_match"] and check["header_match"] and not check["missing"]
    data["Table"][-1][0]=rows[-1][0].upper()
    diff=compare_calculation({"Table":rows},data)["Table"]
    assert diff["only_case_or_padding"] and diff["different_columns"]==["item"] and diff["extra"]==1
    data["Table"][-1]=rows[1]
    mismatch=compare_calculation({"Table":rows},data)["Table"]
    assert mismatch["extra"]==mismatch["missing"]==1
    with pytest.raises(ValueError):
        compare_calculation({"Other":rows},data)
    with pytest.raises(GuestError):
        create_workbook({"sheets":{"Big":[[1]]*20002}},BytesIO())


def test_qa_reviews_only_executed_program():
    import hashlib
    import pytest
    from agency.quality import implementation_evidence
    source="x = int('2')  # developer commentary"
    digest=hashlib.sha256(source.encode()).hexdigest()
    data=implementation_evidence(source,digest)
    from agency.privacy import model_context
    observed=model_context(data)
    assert data["sha256"] == digest and "int(" in observed
    assert "commentary" not in observed and "incomplete structured data" not in observed
    with pytest.raises(ValueError):
        implementation_evidence(source.replace("int","str"),digest)


def test_mixed_queue_executes_local_order_during_codex_pause(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agency.engine import Agency
    from agency.orders import OrderExecutor
    from agency.store import Store

    clock = virtual_quota_clock(monkeypatch)
    store = Store(tmp_path / "state.sqlite3", simulation=True)
    orders = OrderExecutor(tmp_path / "orders", store)
    calls = []

    async def execute(oid):
        calls.append(oid)
        if len(calls) == 1:
            raise CodexLimitError("quota unavailable", launched=False)
        return orders.result(oid, "qa_passed", None, None, "fixture")

    agency = Agency(store, [], orders=orders, intelligent=SimpleNamespace(run=execute),
                    stop_file=tmp_path / "stop.flag", external_writes=False)
    orders.create("ai-first", "fixture", {"kind": "intelligent"})
    local = orders.create("local", "CSV summary", {"kind": "sales_summary", "source": "input.csv",
                         "deadline": (clock.point + timedelta(minutes=30)).isoformat()})
    (local / "input" / "input.csv").write_text("category,amount\nA,12.50\nA,2.50\n", encoding="utf8")
    for oid in ("ai-first", "local"):
        assert agency.enqueue_order(oid)
    # Simulate an unavailable provider while retaining a ready AI job ahead of the local job.
    store.update(ai_paused_until=(clock.point + timedelta(hours=2)).isoformat())
    store.update(paused=True)
    assert not asyncio.run(agency.process_one())
    store.update(paused=False)
    agency.stop_file.touch()
    assert not asyncio.run(agency.process_one())
    agency.stop_file.unlink()
    assert asyncio.run(agency.process_batch())
    assert calls == []
    assert store.query("SELECT state,attempts FROM tasks ORDER BY id") == [
        {"state": "pending", "attempts": 0}, {"state": "done", "attempts": 1}]
    assert store.query("SELECT status FROM orders WHERE id='local'") == [{"status": "qa_passed"}]
    assert "1500" in (local / "output" / "summary.csv").read_text("utf8")
    assert not asyncio.run(agency.process_one())
    clock.point += timedelta(hours=2)
    assert asyncio.run(agency.process_one())
    assert calls == ["ai-first"]
    assert store.query("SELECT state FROM tasks ORDER BY id") == [{"state": "pending"}, {"state": "done"}]
    clock.point += timedelta(minutes=11)
    assert asyncio.run(agency.process_one())
    assert calls == ["ai-first", "ai-first"]
    assert store.query("SELECT state,attempts FROM tasks ORDER BY id") == [
        {"state": "done", "attempts": 2}, {"state": "done", "attempts": 1}]
