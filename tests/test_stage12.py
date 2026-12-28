import asyncio
import json
from types import SimpleNamespace

import pytest

from agency import universal
from agency.assessment import execution_spec
from agency.codex import Codex
from agency.intelligent import IntelligentOrders
from agency.orders import OrderExecutor, OrderError
from agency.project_container import ContainerProject, IMAGE
from agency.source_archive import SourceArchive
from agency.store import Store
from agency.table_delivery import render, verify_rows
from agency.wasm import GuestError


def test_offline_child_transport(monkeypatch):
    from agency.research import PublicResearch, ResearchError
    monkeypatch.setattr("subprocess.run",lambda *a,**kw:pytest.fail("Unexpected child process"))
    with pytest.raises(ResearchError,match="Offline test"):
        PublicResearch({"example.org"})._external("https://example.org/")


def test_universal_table(tmp_path, monkeypatch):
    db = Store(tmp_path/"trial.db",simulation=True)
    db.update(mode="sandbox")
    orders = OrderExecutor(tmp_path/"orders",db)
    model = Codex("skills")
    worker = IntelligentOrders(orders,model,None,tmp_path/"lib",universal=True,
                               project_runtime=ContainerProject(IMAGE,wsl=True))
    agency = SimpleNamespace(store=db,intelligent=worker,container_ready=True)
    spec = execution_spec(agency,"Сформировать XLSX из CSV в Excel",["data.csv"])
    assert spec["runtime"]=="universal" and spec["deliverable"]=="xlsx"
    orders.create("test","Convert data to Excel",spec)
    (orders.workspace("test")/"input/data.csv").write_text("n\n3\n")
    calls=[]
    async def quota():
        return {"quota":{"primary":{"used_percent":0}},"limit_reached":False}
    async def develop(*args,**kwargs):
        calls.append(args[4])
        doc = {"sheets":{"Report":[["n"],[len(calls)+1]]}}
        return {"edits":[dict(path="result.json",text=json.dumps(doc),delete=False)]}
    async def ask(task,prompt,context,schema):
        if "rows" not in context:
            return {"requirements":["Match original number"]}
        ok = context["rows"]["Report"][1][0]==3
        return dict(passed=ok,defects=[] if ok else ["wrong number"])
    monkeypatch.setattr(model,"quota",quota)
    monkeypatch.setattr(universal,"develop",develop)
    monkeypatch.setattr(worker,"ask",ask)
    assert asyncio.run(worker.run("test")).status=="qa_passed"
    assert len(calls)==2 and "wrong number" in calls[1]["last"]["failure"]
    assert orders.verified_delivery("test").name=="result.xlsx"
    (orders.workspace("test")/"output/result.xlsx").write_bytes(b"changed")
    with pytest.raises(OrderError):
        orders.verified_delivery("test")


def test_provenance(tmp_path):
    db=Store(tmp_path/"trial.db",simulation=True)
    archive=SourceArchive(db,"one")
    url="https://example.org/"
    quote="Test organisation 7707083893"
    archive.save(url,quote.encode())
    proof=[[dict(url=url,quote=quote)]]
    sheets={"List":[["ИНН"],["7707083893"]]}
    assert verify_rows(sheets,proof,SourceArchive(db,"one"),1,"ИНН")
    for source, count, brief in [(SourceArchive(db,"two"),1,""),(archive,2,""),(archive,1,"ЕГРЮЛ")]:
        with pytest.raises(GuestError):
            verify_rows(sheets,proof,source,count,brief)
    with pytest.raises(GuestError):
        verify_rows({"List":sheets["List"]+[["7707083893"]]},proof*2,archive,2,"")
    db.write("UPDATE public_sources SET body=?", (b"other",))
    from agency.research import ResearchError
    with pytest.raises(ResearchError):
        archive.read(url)


def test_csv():
    raw, rows=render({"sheets":{"one":[["x"],[3]]}},"csv")
    assert rows["CSV"][1]==["3"] and raw.startswith(b"\xef\xbb\xbf")
    with pytest.raises(GuestError):
        render({"sheets":{"one":[["x"],["=1+1"]]}},"csv")


def test_batch_restart_and_duplicates(tmp_path):
    db=Store(tmp_path/"local.db",simulation=True)
    archive=SourceArchive(db,"batch")
    rows=[["ИНН","Name"]]
    proofs=[]
    for index in range(200):
        digits=str(900000000+index)
        check=sum(int(c)*w for c,w in zip(digits,(2,4,10,3,5,9,4,6,8)))%11%10
        key=digits+str(check)
        rows.append([key,f"Synthetic {index}"])
        url=f"https://data.example/{index}"
        text=f"Synthetic record {index}. Identifier {key}."
        archive.save(url,text.encode())
        proofs.append([dict(url=url,quote=text)])
    archive=SourceArchive(Store(db.path,simulation=True),"batch")
    _, actual=render({"sheets":{"Data":rows}},"xlsx")
    assert len(verify_rows(actual,proofs,archive,200,"ИНН"))==200
    proofs[-1]=proofs[0]
    with pytest.raises(GuestError):
        verify_rows(actual,proofs,archive,200,"ИНН")


def test_marketplace_route_is_pinned(tmp_path,monkeypatch):
    from agency.sandbox import SandboxRun
    from agency.sandbox_public import PublicCase
    from agency import sandbox,project_container
    case=PublicCase("992","Data","Report","intelligent","Analyze",budget=900,days=1,
                    scope="Prepare XLSX",attachments={})
    monkeypatch.setattr(sandbox,"public_batch",lambda folder, keys:({"992":case},[],"demo"))
    monkeypatch.setattr(project_container,"image_ready",lambda:True)
    run=SandboxRun.marketplace(tmp_path,public_dir=tmp_path,universal=True,guest=object())
    assert run.public_spec()["runtime"]=="universal"
    with pytest.raises(ValueError,match="Cannot change executor"):
        SandboxRun.marketplace(tmp_path,public_dir=tmp_path)
    run.agency.container_ready=False
    assert run.public_spec() is None


def test_archive_links_and_replay(tmp_path):
    from agency.toolbox import Toolbox
    from agency.research import parse_page
    from hashlib import sha256
    store=Store(tmp_path/"source.sqlite",simulation=True)
    archive=SourceArchive(store,"one")
    url="https://research.example/"
    archive.remember("test",[{"url":url,"excerpt":"test"}])
    def box():
        return Toolbox(None,{},lambda:None,None,(),True,archive=archive)
    raw=b'<a href="/about">About</a><a href="https://other.example/">Other</a>'
    tool=box()
    tool.reader.fetch=lambda u:(parse_page(u,raw),sha256(raw).hexdigest(),raw)
    args=dict(url=url,offset=0,quote="")
    first=json.loads(asyncio.run(tool.invoke("page",args)))
    assert [r["url"] for r in first["links"]]==[url+"about"]
    replay=box()
    replay.reader.fetch=lambda u:pytest.fail("unexpected repeat")
    assert json.loads(asyncio.run(replay.invoke("page",args)))==first
    assert url+"about" in replay.hits
