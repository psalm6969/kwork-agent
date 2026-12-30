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


def test_transient_quota_read(monkeypatch):
    from agency.codex import CodexError
    model=Codex("skills")
    calls=[]
    async def inspect(**kwargs):
        calls.append(1)
        if len(calls)<3:
            raise CodexError("RPC read failed")
        return {"quota":{"primary":{"used_percent":42}},"subscription_only":True,"limit_reached":False}
    async def pause(seconds):
        assert seconds in (1,2)
    monkeypatch.setattr(model,"inspect",inspect)
    monkeypatch.setattr(asyncio,"sleep",pause)
    assert asyncio.run(model.quota())["subscription_only"] and len(calls)==3


def test_rpc_failure_is_not_an_official_limit(tmp_path,monkeypatch):
    from agency.engine import Agency
    from agency.codex import CodexError,QuotaReadError,CodexLimitError
    from datetime import datetime,timezone
    model=Codex("skills")
    async def inspect(**kwargs):
        raise CodexError("Service unreachable")
    async def login():
        return True
    async def pause(seconds):
        assert seconds in (1,2)
    monkeypatch.setattr(model,"inspect",inspect)
    monkeypatch.setattr(model,"check_login",login)
    monkeypatch.setattr(asyncio,"sleep",pause)
    monkeypatch.setattr(model,"_invoke",lambda *a,**kw:pytest.fail("Unexpected inference"))
    with pytest.raises(QuotaReadError) as error:
        asyncio.run(model.run("simple","test",{}))
    assert not error.value.launched
    db=Store(tmp_path/"test.db",simulation=True)
    agent=Agency(db,[],codex=model)
    start=datetime.now(timezone.utc)
    short=datetime.fromisoformat(agent.defer_quota(error.value))
    assert 19 <= (short-start).total_seconds() <= 22
    long=agent.defer_quota(CodexLimitError("Provider limit",retry_at=start.timestamp()+3600))
    assert agent.defer_quota(QuotaReadError())==long


def test_yandex_transport(monkeypatch):
    import socket
    from agency import research,yandex_transport
    from agency.research import PublicResearch,ResearchError
    hosts={"example.ru","example.su","example.org","kwork.ru"}
    reader=PublicResearch(hosts)
    calls=[]
    monkeypatch.setattr(research,"os",SimpleNamespace(name="nt"))
    monkeypatch.setattr(research.time,"sleep",lambda _:None)
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**kw:[(0,0,0,0,("8.8.8.8",443))])
    def read(url,ip,limit):
        calls.append((url,ip,limit))
        return 200,"text/html",b"User-agent: *\nDisallow: /private" if url.endswith("robots.txt") else b"<p>ok</p>"
    monkeypatch.setattr(yandex_transport,"read",read)
    monkeypatch.setattr(reader,"_external",lambda url:pytest.fail("Wrong transport"))
    reader.fetch("https://example.ru/index")
    assert [c[0] for c in calls]==["https://example.ru/robots.txt","https://example.ru/index"]
    for url in ("https://example.ru/private","https://kwork.ru/","http://example.su/"):
        with pytest.raises(ResearchError):
            reader.fetch(url)
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**kw:[(0,0,0,0,("127.0.0.1",443))])
    with pytest.raises(ResearchError):
        reader.fetch("https://example.su/")
    assert len(calls)==2


def test_commercial_decisions(tmp_path):
    from agency.assessment import decision, resources
    from agency.platform import Project
    from dataclasses import replace
    db=Store(tmp_path/"pilot.sqlite",simulation=True)
    agency=SimpleNamespace(store=db,codex=None)
    card=Project("sandbox","1","https://example.org/","Собрать в Excel","Отчёт Excel",500,1000,"2 дня",None,"Data")
    row=dict(score=90,technical={"status":"feasible"},safety={"status":"allowed"},
             draft=dict(price=1000,days=2),estimate=dict(outlook="unviable",hours_low=20,hours_high=30,
             http_requests_low=100,http_requests_high=200,calls_low=2,calls_high=4))
    result=decision(agency,card,row)
    assert result["decision"]=="REVIEW"
    econ=result["economics"]
    assert econ["machine_hours"]==[20,30] and econ["founder_minutes"] is None
    assert econ["http_requests"]==[100,200] and econ["model_calls"]==[2,4]
    assert "daily_left" not in resources(agency)
    row["estimate"]["outlook"]="viable"
    assert decision(agency,card,row)["decision"]=="APPROVE"
    # A saved decision already contains technical.score. Re-evaluating it
    # must be idempotent and must not raise duplicate-keyword TypeError.
    row.update(decision(agency,card,row))
    row["technical"]["score"] = 10
    repeated = decision(agency,card,row)
    assert repeated["decision"] == "APPROVE"
    assert repeated["technical"]["score"] == row["score"] == 90
    assert decision(agency,replace(card,description="взлом"),row)["decision"]=="REJECT"
    assert decision(agency,replace(card,description="Excel, только VBA"),row)["decision"]=="REJECT"
    assert decision(agency,replace(card,budget_max=100),row)["decision"]=="REJECT"
    assert decision(agency,replace(card,platform="kwork"),row)["decision"]=="REVIEW"
    db.update(min_net_kopecks=91000)
    assert decision(agency,card,row)["decision"]=="REJECT"


def test_legacy_rejection_is_reassessed(tmp_path,monkeypatch):
    from agency.sandbox import SandboxRun
    from agency.engine import fingerprint
    from agency.store import now
    from agency.codex import CodexResult
    model=Codex("skills")
    run=SandboxRun.marketplace(tmp_path,["29"],model=model,guest=object())
    card=asyncio.run(run.market.detail("29"))
    old=dict(project_id="sandbox/29",score=10,reason="obsolete",draft=None,
             estimate={"outlook":"unviable"})
    run.store.write("INSERT INTO project_analysis VALUES(?,?,?,?,?,?)",
                    (card.platform,card.id,fingerprint(card,model.legacy_analysis_version()),10,json.dumps(old),now()))
    run.store.upsert(card,viewed=True)
    calls=[]
    async def analyze(payload):
        calls.append(1)
        return CodexResult({"projects":[dict(old,score=65)]},"python","low",0,{})
    async def quota():
        return {}
    monkeypatch.setattr(model,"analyze",analyze)
    monkeypatch.setattr(model,"quota",quota)
    item={"platform":card.platform,"id":card.id}
    asyncio.run(run.agency._analyze([item]))
    asyncio.run(run.agency._analyze([item]))
    assert calls==[1]
    assert {r["score"] for r in run.store.query("SELECT score FROM project_analysis")}=={10,65}


def test_execution_only(tmp_path,monkeypatch):
    from agency import sandbox,project_container
    from agency.sandbox_public import PublicCase
    case=PublicCase("991","Data","Собрать Excel","intelligent","Собрать Excel",budget=900,days=1,
                    scope="XLSX",attachments={},pilot="Пилот",pilot_rows=4,target_rows=40)
    monkeypatch.setattr(sandbox,"public_batch",lambda folder,keys:({"991":case},[],"demo"))
    monkeypatch.setattr(project_container,"image_ready",lambda:True)
    opts=dict(keys=["991"],public_dir=tmp_path,universal=True,guest=object())
    run=sandbox.SandboxRun.marketplace(tmp_path,eval_mode="EXECUTION_EVAL",**opts)
    asyncio.run(run.run_market(steps=1))
    assert run.market.state()["stage"]=="queued"
    spec=json.loads((run.orders.workspace("991-pilot")/"requirements.json").read_text("utf8"))
    assert spec["target_rows"]==4 and not run.store.query("SELECT 1 FROM sandbox_receipts")
    with pytest.raises(ValueError,match="evaluation mode"):
        sandbox.SandboxRun.marketplace(tmp_path,**opts)
    run.agency.stop()
    assert asyncio.run(run.run_market())["halted"]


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
        return {"subscription_only":True,"quota":{"primary":{"used_percent":0}},"limit_reached":False}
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
