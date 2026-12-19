"""Fixture and buyer checks only. No model, browser or production DB."""
import asyncio
import json
from io import BytesIO
from zipfile import ZipFile, ZIP_STORED

import pytest
from openpyxl import Workbook, load_workbook
from agency.codex import Codex
from agency.engine import eligible
from agency.materials import Material
from agency.orders import OrderError, digest, read_brief_snapshot
from agency.platform import Proposal, PlatformError
from agency.project_runtime import unpack
from agency.sandbox import SandboxRun, TRIALS
from agency.sandbox_commercial import OFFERS, TERMS, materials, order_id
from agency.sandbox_buyer_checks import expected, workbook_ok, vectors
from agency.privacy import has_credentials


@pytest.fixture(autouse=True)
def no_models(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No model calls during preparation")
    monkeypatch.setattr(Codex, "run", forbidden)
    monkeypatch.setattr(Codex, "inspect", forbidden)


def award(run):
    key = run.case.id
    budget, days = TERMS[key][:2]
    offer = Proposal(key, "Оценка", "Проверка работы виртуального покупателя", budget, days)
    asyncio.run(run.market.submit(offer, lambda: None))
    run.market.decide()
    asyncio.run(run.step())


@pytest.mark.parametrize("key", OFFERS)
def test_prepare_only(tmp_path,key):
    assert TRIALS[key] == OFFERS[key]
    r = SandboxRun(tmp_path/key,OFFERS[key],use_full_quota=True)
    assert not r.use_full_quota
    p, = asyncio.run(r.market.scan())
    assert eligible(p,r.store.settings())[0]
    budget, days, question, answer, change = TERMS[key]
    assert p.budget_max == budget and str(days) in p.listing_time
    assert change not in p.description
    award(r)
    assert r.market.state()["stage"] == "queued"
    home = r.orders.workspace(key)
    brief = (home/"task.md").read_text(encoding="utf8")
    assert answer in brief and change not in brief and not has_credentials(brief)
    assert question in [m["body"] for m in r.store.query("SELECT body FROM messages")]
    assert not r.store.query("SELECT * FROM finance")
    with pytest.raises(OrderError):
        r.settle()
    with pytest.raises(OrderError):
        asyncio.run(r.input(2))
    if key >= "32":
        tree = unpack((home/"input/project.zip").read_bytes())
        assert not any("buyer" in k or "oracle" in k for k in tree)
        assert list(vectors(key,1,True)) != list(vectors(key,2,True))
        assert r.agency.intelligent.project_runtime.wsl
    assert not r.store.query("SELECT * FROM codex_runs")


def workbook(key,rev, mutate=None, compressed=False, non_inline=False):
    book=Workbook()
    book.remove(book.active)
    for sheet, values in expected(key,rev).items():
        page=book.create_sheet(sheet)
        for row in values:
            page.append(row)
    if mutate:
        mutate(book)
    buf=BytesIO()
    book.save(buf)
    if key != "29" or compressed:
        return buf.getvalue()
    stored=BytesIO()
    with ZipFile(buf) as src, ZipFile(stored,"w",compression=ZIP_STORED) as dst:
        for name in src.namelist():
            data=src.read(name)
            if non_inline and name.startswith("xl/worksheets/"):
                data=data.replace(b't="inlineStr"><is><t>warehouse</t></is>',
                                  b't="str"><v>warehouse</v>')
            dst.writestr(name,data)
    return stored.getvalue()


@pytest.mark.parametrize("key", ["29","30","31"])
def test_buyer_workbook_versions(key):
    v1=workbook(key,1)
    if key == "29":
        stock = expected(key,1)["Stock"]
        assert len(stock) == 5201
        assert stock[1] == ("W0","SK00000",2,-4,1200)
        assert expected(key,2)["Stock"] == stock
        assert expected(key,2)["Summary"] == expected(key,1)["Summary"]
    assert workbook_ok(key,1,v1)
    assert not workbook_ok(key,2,v1)
    assert workbook_ok(key,2,workbook(key,2))


@pytest.mark.parametrize("rev", [1,2])
def test_stock_buyer_requires_complete_uncompressed_inline_workbook(rev):
    def omit_stock(book):
        if "Stock" in book.sheetnames:
            book.remove(book["Stock"])
    assert not workbook_ok("29",rev,workbook("29",rev,omit_stock))
    assert not workbook_ok("29",rev,workbook("29",rev,compressed=True))
    assert not workbook_ok("29",rev,workbook("29",rev,non_inline=True))
    assert not workbook_ok("29",rev,workbook("29",rev,lambda b: setattr(b["Stock"]["D2"],"value",999999)))


def test_revisions_and_finance_guard(tmp_path):
    # Test the buyer protocol with an in-memory oracle fixture, not an executor result.
    run=SandboxRun(tmp_path/"test",OFFERS["31"],guest=object())
    award(run)
    first = run.orders.workspace("31")
    async def receipt(rev):
        artifact=Material(f"fixture{rev}.xlsx",workbook("31",rev))
        return await run.market.submit_delivery(order_id("31",rev),artifact,rev,lambda:None)
    with pytest.raises(PlatformError):
        asyncio.run(receipt(2))
    assert asyncio.run(receipt(1))=="revision_requested"
    with pytest.raises(OrderError):
        run.settle()
    run.store.write("UPDATE orders SET status='revision_required' WHERE id='31'")
    run.market.change("revision_requested")
    asyncio.run(run.step())
    second=run.orders.workspace("31-r2")
    assert TERMS["31"][4] in (second/"task.md").read_text(encoding="utf8")
    specs=[json.loads((p/"requirements.json").read_bytes()) for p in (first,second)]
    assert specs[0]["deadline"]==specs[1]["deadline"]
    assert run.status()["revision"]==2
    assert asyncio.run(receipt(2))=="accepted"
    run.settle()
    run.settle()
    assert len(run.store.query("SELECT * FROM finance"))==2


def test_delivery_uses_qa_bytes_after_staging_tamper(tmp_path, monkeypatch):
    run = SandboxRun(tmp_path/"test",OFFERS["31"],guest=object())
    award(run)
    home = run.orders.workspace("31")
    output = home/"output/result.xlsx"
    approved = workbook("31",1)
    output.write_bytes(approved)
    _, _, hashes = read_brief_snapshot(home/"task.md",home/"requirements.json")
    run.orders.certify("31",home/"qa/result.json",dict(
        input_snapshot=True,status="qa_passed",file=output.name,sha256=digest(output),
        inputs={"input/directory.json":digest(home/"input/directory.json")},**hashes))
    run.store.write("UPDATE orders SET status='qa_passed' WHERE id='31'")
    changed = workbook("31",1,lambda b: b.create_sheet("Changed"))
    assert changed != approved
    submit = run.market.submit_delivery

    async def interfere(order_id, artifact, revision, before_send):
        (home/"delivery"/output.name).write_bytes(changed)
        return await submit(order_id,artifact,revision,before_send)

    monkeypatch.setattr(run.market,"submit_delivery",interfere)
    for _ in range(2):
        assert asyncio.run(run.agency.deliver_order(run.market,"31",1,approved=True)) == "revision_requested"
        receipt, = run.store.query("SELECT * FROM sandbox_deliveries")
        assert receipt["digest"] == digest(output)
        assert (run.root/"buyer"/receipt["name"]).read_bytes() == approved
        assert output.read_bytes() == approved
    with pytest.raises(PlatformError):
        asyncio.run(submit("31",output,1,lambda:None))
    with pytest.raises(PlatformError):
        asyncio.run(submit("31",Material(output.name,changed),1,lambda:None))
    run.store.write("UPDATE orders SET status='revision_required' WHERE id='31'")
    with pytest.raises(OrderError):
        asyncio.run(run.agency.deliver_order(run.market,"31",1,approved=True))


def test_material_sizes():
    book=load_workbook(BytesIO(materials("29")["stock.xlsx"]),read_only=True)
    assert sum(1 for row in book.active.values)==6241
    book.close()
    assert len(materials("30")["transactions.csv"].splitlines())==54001
    directory=json.loads(materials("31")["directory.json"])
    assert sum(len(p["results"]) for p in directory["pages"])==80


class SimulatedCrash(BaseException):
    """An interruption that is not handled as an ordinary order error."""


def recovery_run(root):
    return SandboxRun(root, OFFERS["31"], ai=True, guest=object())


def approved_recovery_fixture(run, revision):
    oid = order_id("31", revision)
    home = run.orders.workspace(oid)
    output = home / "output/result.xlsx"
    output.write_bytes(workbook("31", revision))
    _, _, hashes = read_brief_snapshot(home / "task.md", home / "requirements.json")
    run.orders.certify(oid, home / "qa/result.json", dict(
        input_snapshot=True, status="qa_passed", file=output.name, sha256=digest(output),
        inputs={"input/directory.json": digest(home / "input/directory.json")}, **hashes))
    run.store.write("UPDATE orders SET status='qa_passed' WHERE id=?", (oid,))
    task, = run.store.query("SELECT id FROM tasks WHERE kind='order' AND json_extract(payload,'$.order_id')=?", (oid,))
    run.store.finish(task["id"], "done", "fixture QA")
    run.market.change("qa_passed", revision=revision)


def first_recovery_fixture(root):
    run = recovery_run(root)
    budget, days = TERMS["31"][:2]
    asyncio.run(run.market.submit(Proposal("31", "Тест", "Согласование", budget, days), lambda: None))
    run.market.decide()
    with run.store.connection(immediate=True) as db:
        run.market.exchange_message(db, "scope-confirmation", TERMS["31"][3])
    assert run.negotiate(1, "Условия согласованы")
    asyncio.run(run.step())
    approved_recovery_fixture(run, 1)
    return run


def no_repeat_delivery(run, monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("Повторная сдача при сохранённой квитанции")
    monkeypatch.setattr(run.agency, "deliver_order", forbidden)


def pause_quota(run):
    from datetime import datetime, timedelta, timezone
    run.store.update(ai_paused_until=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())


@pytest.mark.parametrize("boundary", ["receipt", "order_status"])
def test_f02_resume_first_receipt(tmp_path, monkeypatch, boundary):
    root = tmp_path / "recovery"
    run = first_recovery_fixture(root)
    if boundary == "receipt":
        submit = run.market.submit_delivery

        async def crash(*args, **kwargs):
            assert await submit(*args, **kwargs) == "revision_requested"
            raise SimulatedCrash

        monkeypatch.setattr(run.market, "submit_delivery", crash)
    else:
        def crash(stage, *args, **kwargs):
            assert stage == "revision_requested"
            raise SimulatedCrash

        monkeypatch.setattr(run.market, "change", crash)

    with pytest.raises(SimulatedCrash):
        asyncio.run(run.step())
    assert run.market.state()["stage"] == "qa_passed"
    assert run.store.query("SELECT verdict FROM sandbox_deliveries") == [{"verdict": "revision_requested"}]
    if boundary == "order_status":
        assert run.store.query("SELECT status FROM orders WHERE id='31'") == [{"status": "revision_required"}]
    pause_quota(run)
    for _ in range(2):
        recovered = recovery_run(root)
        no_repeat_delivery(recovered, monkeypatch)
        asyncio.run(recovered.step())
        assert recovered.market.state()["stage"] == "revision_requested"
        assert recovered.store.query("SELECT status FROM orders WHERE id='31'") == [{"status": "revision_required"}]
        assert recovered.store.query("SELECT count(*) n FROM sandbox_deliveries") == [{"n": 1}]
        assert recovered.store.query("SELECT count(*) n FROM finance") == [{"n": 0}]


@pytest.mark.parametrize("after_enqueue", [False, True])
def test_f02_revision_queue_recovery(tmp_path, monkeypatch, after_enqueue):
    root = tmp_path / "recovery"
    run = first_recovery_fixture(root)
    asyncio.run(run.step())
    assert run.market.state()["stage"] == "revision_requested"
    assert run.negotiate(2, "Правка согласована")
    enqueue = run.agency.enqueue_order

    def crash(oid):
        if after_enqueue:
            assert enqueue(oid)
        raise SimulatedCrash

    monkeypatch.setattr(run.agency, "enqueue_order", crash)
    with pytest.raises(SimulatedCrash):
        asyncio.run(run.step())
    assert run.market.state()["stage"] == "revision_requested"
    assert run.store.query("SELECT id,status FROM orders ORDER BY id") == [
        {"id": "31", "status": "superseded"}, {"id": "31-r2", "status": "planned"}]
    spec_path = run.orders.workspace("31-r2") / "requirements.json"
    spec_bytes = spec_path.read_bytes()
    prior = run.store.query("SELECT id FROM tasks WHERE kind='order' AND json_extract(payload,'$.order_id')='31-r2'")
    assert len(prior) == int(after_enqueue)
    pause_quota(run)
    recovered = recovery_run(root)
    asyncio.run(recovered.step())
    assert recovered.market.state()["stage"] == "queued"
    assert recovered.market.state()["revision"] == 2
    task, = recovered.store.query("SELECT id FROM tasks WHERE kind='order' AND json_extract(payload,'$.order_id')='31-r2'")
    if after_enqueue:
        assert task == prior[0]
    for _ in range(2):
        recovered = recovery_run(root)
        asyncio.run(recovered.step())
        assert spec_path.read_bytes() == spec_bytes
        assert recovered.store.query("SELECT id FROM tasks WHERE kind='order' AND json_extract(payload,'$.order_id')='31-r2'") == [task]
        assert recovered.store.query("SELECT count(*) n FROM sandbox_agreements") == [{"n": 2}]
        assert recovered.store.query("SELECT count(*) n FROM sandbox_deliveries") == [{"n": 1}]


@pytest.mark.parametrize("boundary", ["income", "accepted"])
def test_f02_final_receipt_and_finance_recovery(tmp_path, monkeypatch, boundary):
    root = tmp_path / "recovery"
    run = first_recovery_fixture(root)
    asyncio.run(run.step())
    assert run.negotiate(2, "Правка согласована")
    asyncio.run(run.step())
    approved_recovery_fixture(run, 2)
    if boundary == "income":
        record = run.store.record_finance

        def crash(order, kind, amount, reference):
            result = record(order, kind, amount, reference)
            assert kind == "income"
            raise SimulatedCrash

        monkeypatch.setattr(run.store, "record_finance", crash)
    else:
        def crash(stage, *args, **kwargs):
            assert stage == "accepted"
            raise SimulatedCrash

        monkeypatch.setattr(run.market, "change", crash)
    with pytest.raises(SimulatedCrash):
        asyncio.run(run.step())
    assert run.market.state()["stage"] == "qa_passed"
    assert run.store.query("SELECT verdict FROM sandbox_deliveries ORDER BY revision") == [
        {"verdict": "revision_requested"}, {"verdict": "accepted"}]
    assert len(run.store.query("SELECT id FROM finance")) == (1 if boundary == "income" else 2)
    if boundary == "accepted":
        assert run.store.query("SELECT status FROM orders WHERE id='31-r2'") == [{"status": "accepted"}]
    pause_quota(run)
    for _ in range(2):
        recovered = recovery_run(root)
        no_repeat_delivery(recovered, monkeypatch)
        asyncio.run(recovered.step())
        assert recovered.market.state()["stage"] == "accepted"
        assert recovered.store.query("SELECT status FROM orders WHERE id='31-r2'") == [{"status": "accepted"}]
        assert recovered.store.query("SELECT kind,amount_kopecks FROM finance ORDER BY id") == [
            {"kind": "income", "amount_kopecks": TERMS["31"][0] * 100},
            {"kind": "commission", "amount_kopecks": -TERMS["31"][0] * 10}]
        assert recovered.store.query("SELECT count(*) n FROM finance_refs") == [{"n": 2}]
        assert recovered.store.query("SELECT count(*) n FROM sandbox_deliveries") == [{"n": 2}]
        assert recovered.store.query("SELECT count(*) n FROM tasks WHERE kind='order'") == [{"n": 2}]
        assert recovered.store.query("SELECT free_connects FROM sandbox_wallet") == [{"free_connects": 2}]


def test_f02_refuses_tampered_receipt_artifact(tmp_path, monkeypatch):
    root = tmp_path / "recovery"
    run = first_recovery_fixture(root)
    assert asyncio.run(run.agency.deliver_order(run.market, "31", 1, approved=True)) == "revision_requested"
    receipt, = run.store.query("SELECT name FROM sandbox_deliveries")
    (root / "buyer" / receipt["name"]).write_bytes(b"tampered")
    recovered = recovery_run(root)
    no_repeat_delivery(recovered, monkeypatch)
    with pytest.raises(OrderError, match="сохранённый файл"):
        asyncio.run(recovered.step())
    assert recovered.market.state()["stage"] == "qa_passed"
    assert not recovered.store.query("SELECT * FROM finance")


@pytest.mark.parametrize("tamper", [False, True])
def test_f02_resume_uncommitted_revision_workspace(tmp_path, monkeypatch, tamper):
    root = tmp_path / "recovery"
    run = first_recovery_fixture(root)
    asyncio.run(run.step())
    assert run.negotiate(2, "Правка согласована")
    create_files = run.orders._create_files

    def crash(*args, **kwargs):
        create_files(*args, **kwargs)
        raise SimulatedCrash

    monkeypatch.setattr(run.orders, "_create_files", crash)
    with pytest.raises(SimulatedCrash):
        asyncio.run(run.step())
    revision = run.orders.workspace("31-r2")
    before = (revision / "requirements.json").read_bytes()
    assert run.store.query("SELECT id,status FROM orders") == [{"id": "31", "status": "revision_required"}]
    assert revision.is_dir()
    pause_quota(run)
    recovered = recovery_run(root)
    if tamper:
        (revision/"input"/"unexpected.csv").write_text("leave me alone", encoding="utf8")
        with pytest.raises(OrderError, match="несогласованные материалы"):
            asyncio.run(recovered.step())
        assert (revision/"input"/"unexpected.csv").read_text("utf8") == "leave me alone"
        assert not recovered.store.query("SELECT id FROM orders WHERE id='31-r2'")
    else:
        asyncio.run(recovered.step())
        assert recovered.market.state()["stage"] == "queued"
        assert (revision / "requirements.json").read_bytes() == before
        assert recovered.store.query("SELECT count(*) n FROM tasks WHERE kind='order'") == [{"n": 2}]
        assert recovered.store.query("SELECT status FROM orders WHERE id='31'") == [{"status": "superseded"}]


def test_f02_marketplace_recovers_receipt_during_quota_pause(tmp_path, monkeypatch):
    root = tmp_path / "recovery"
    run = first_recovery_fixture(root)
    assert asyncio.run(run.agency.deliver_order(run.market, "31", 1, approved=True)) == "revision_requested"
    run.store.write("UPDATE orders SET status='revision_required' WHERE id='31'")
    pause_quota(run)
    recovered = SandboxRun.marketplace(root, ["31"], guest=object())
    no_repeat_delivery(recovered, monkeypatch)
    result = asyncio.run(recovered.run_market(steps=2, wait_quota=False))
    assert result["waiting_quota"] and result["buyers"] == {"31": "revision_requested"}
    assert recovered.store.query("SELECT count(*) n FROM sandbox_deliveries") == [{"n": 1}]
    assert recovered.store.query("SELECT count(*) n FROM finance") == [{"n": 0}]
