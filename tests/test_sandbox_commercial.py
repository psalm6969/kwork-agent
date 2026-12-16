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
