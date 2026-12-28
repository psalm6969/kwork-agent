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
