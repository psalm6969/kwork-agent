import asyncio
from unittest.mock import AsyncMock

import pytest

from agency import universal
from agency.app_session import Session
from agency.codex import Codex, CodexError, QuotaReadError, require_subscription


def test_policy_and_budget(monkeypatch):
    proc = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", proc)
    model = Codex(".")
    model.quota = AsyncMock(return_value={"quota":{"primary":{"used_percent":1}}, "limit_reached":False})
    for tier in (5,6):
        with pytest.raises(CodexError):
            universal.validate_plan(dict(criteria=["x"],workers=[dict(tier=tier)]))
    async def start(pair):
        async with Session(model,pair,lambda:None,"test").open():
            pytest.fail()
    for pair in [("gpt-6.3-astra","medium"),universal.TIERS[0]]:
        with pytest.raises(CodexError):
            asyncio.run(start(pair))
    proc.assert_not_called()
    with pytest.raises(QuotaReadError):
        require_subscription({"read_error":True})
    with pytest.raises(CodexError,match="Empty subscription"):
        require_subscription({})
    snapshot = dict(subscription_only=True,limit_reached=False,quota={"primary":{"used_percent":98}})
    require_subscription(snapshot,reserve=2)
    require_subscription(snapshot)
    snapshot["quota"]["primary"]["resets_at"]=1
    with pytest.raises(QuotaReadError):
        require_subscription(snapshot)


def test_usage_deltas():
    s=Session(None,universal.TIERS[0],lambda:None,"test")
    s.thread,s.turn,s.usage="t","a",{}
    def event(total,last):
        s.account(dict(threadId="t",turnId="a",tokenUsage=dict(total=dict(totalTokens=total),last=dict(totalTokens=last))))
    event(10,10)
    event(17,7)
    event(17,7)
    assert s.usage=={"totalTokens":17}
    s.baseline,s.usage=s.cumulative,{}
    event(22,5)
    assert s.usage=={"totalTokens":5}
    event(1,1)
    assert s.usage["incomplete"]


def test_product_levels_and_missing_inputs():
    from agency.project_qa import product_contract
    from agency.orders import OrderError
    brief="Run python client.py. Include setup.txt."
    demo=product_contract(brief,dict(product="demo"),universal=True)
    assert demo["level"]=="demo" and demo["required"]==["setup.txt"]
    client=product_contract(brief+" HTTP client",dict(product="functional"),universal=True)
    assert client["effects"]==["client"] and client["route"]=="universal"
    for spec in (dict(product="external"),dict(conflict=True),dict(missing=["schema"])):
        with pytest.raises(OrderError):
            product_contract(brief,spec,universal=False)
    with pytest.raises(OrderError,match="Unsupported"):
        product_contract("Include sample.gs",{},universal=True)


def test_checkpoint_scope_and_failed_update(tmp_path):
    from agency.source_archive import SourceArchive
    from agency.store import Store
    from agency.project_runtime import GuestError
    from agency.research import ResearchError
    db=Store(tmp_path/"dry.db",simulation=True)
    a=SourceArchive(db,"order/r1")
    tree={"a.py":"print(1)"}
    a.save_workspace("step",tree)
    a.save_workspace("step",{})
    for invalid in ("../b.py",".hidden","x.map","a/"*9+"b.py","A.py"):
        with pytest.raises(GuestError):
            a.save_workspace("step",{**tree,invalid:""})
    assert SourceArchive(db,"order/r1").workspace("step")==tree
    assert SourceArchive(db,"order/r2").workspace("step") is None
    db.write("UPDATE public_workspace SET snapshot=?", (b"{}",))
    with pytest.raises(ResearchError):
        a.workspace("step")


@pytest.mark.parametrize("ext",["js","mjs","cjs","ts"])
def test_node_policy(ext):
    from agency import project_qa as qa
    entry="app."+ext
    assert qa.derive("node "+entry,{},node=True)["entry"]==entry
    cases=[dict(criterion="number",entry=entry,arguments=[],stdin=str(i),expected_json=str(i)) for i in range(3)]
    assert qa.compile_plan(dict(cases=cases,uncertainties=[]),[entry],node=True)[0][0]==["node",entry]


def test_scan_comprehension():
    import ast
    from agency.project_runtime import validate,GuestError
    src="import json,sys\nprint(json.dumps(['OK' for _ in json.load(sys.stdin)]))"
    got=validate({"oracle.py":src})["oracle.py"]
    assert ast.dump(ast.parse(src))==ast.dump(ast.parse(got))
    with pytest.raises(GuestError):
        validate({"oracle.py":src.replace("OK","password")})


from contextlib import asynccontextmanager
from unittest.mock import patch

from agency import app_session
from agency.intelligent import IntelligentOrders
from agency.orders import OrderExecutor, OrderError
from agency.project_container import ContainerProject, IMAGE
from agency.project_runtime import ProjectPython, Run
from agency.store import Store


def scenario(tmp_path,brief,spec,checks=None):
    db=Store(tmp_path/"trial.db",simulation=True)
    orders=OrderExecutor(tmp_path/"orders",db)
    orders.create("case",brief,dict(kind="technical_project",greenfield=True,runtime="universal",**spec))
    model=Codex("skills")
    model.quota=AsyncMock(return_value=dict(subscription_only=True,quota={"primary":{"used_percent":1}},limit_reached=False))
    return IntelligentOrders(orders,model,None,tmp_path/"lib",universal=True,
        project_runtime=ContainerProject(IMAGE,wsl=True),project_checks={"case":checks})


def proposal(files,cmd=None):
    return dict(edits=[dict(path=k,text=v,delete=False) for k,v in files.items()],
                commands=[dict(argv=cmd or ["python","main.py"],stdin="1")],summary="fixture",limitations="")


def blocked(w,res):
    assert res.status=="needs_review",res.message
    with pytest.raises(OrderError):
        w.orders.verified_delivery("case")
    with pytest.raises(OrderError):
        w.orders.prepare_delivery("case",approved=True)


class Criteria:
    @asynccontextmanager
    async def open(self):
        yield self

    async def ask(self,payload,schema):
        return dict(uncertainties=[],notes=[],cases=[
            dict(entry="main.py",arguments=[],stdin=str(i),criterion="double",expected_json=str(i*2)) for i in range(4)],
            oracle="import json,sys\nprint(json.dumps([int(x['stdin'])*2 for x in json.load(sys.stdin)]))")


def test_auto_criteria_wasi(tmp_path,monkeypatch):
    w=scenario(tmp_path,"Run python main.py to double stdin. Include setup.txt.",dict(product="functional"))
    wasm=ProjectPython(fuel=18_000_000_000)
    monkeypatch.setattr(ContainerProject,"run_command",wasm.run_command)
    monkeypatch.setattr(app_session,"Session",lambda *a:Criteria())
    files={"main.py":"print(2*int(input()))","README.md":"python main.py"}
    dev=AsyncMock(side_effect=[proposal(files),proposal({"setup.txt":"No dependencies"})])
    monkeypatch.setattr(universal,"develop",dev)
    res=asyncio.run(w.run("case"))
    assert res.status=="qa_passed",res.message
    assert dev.await_count==2 and "FILE:" in str(dev.await_args.args[4])
    dest=w.orders.prepare_delivery("case",approved=True)
    assert dest.read_bytes()==w.orders.verified_delivery("case").data
    (w.orders.workspace("case")/"output/project.zip").write_bytes(b"substituted")
    with pytest.raises(OrderError):
        w.orders.prepare_delivery("case",approved=True)


def test_auditor_incomplete_product(tmp_path):
    w=scenario(tmp_path,"Run python main.py to double stdin and persist every input in a database. Include setup.txt.",{})
    with patch.object(universal,"develop",AsyncMock()) as dev:
        res=asyncio.run(w.run("case"))
    blocked(w,res)
    assert "EFFECT" in res.message
    dev.assert_not_called()


@pytest.mark.parametrize("defect",["absent","command","partial","test","demo","unmarked"])
def test_verified_archive_gate(tmp_path,monkeypatch,defect):
    w=scenario(tmp_path,"Run python main.py. Include setup.txt.",dict(product="demo"),
               [(["python","main.py"],"1",2)])
    files={"main.py":"print(2)","README.md":"python main.py","setup.txt":"Install python"}
    if defect!="unmarked":
        files["README.md"]="DEMO\n"+files["README.md"]
    if defect in ("absent","partial"):
        del files["setup.txt"]
    if defect in ("command","partial"):
        files["README.md"]="DEMO\npython missing.py"
    monkeypatch.setattr(ContainerProject,"run_command",lambda *a:Run(int(defect=="test"),"2",""))
    dev=AsyncMock(side_effect=[proposal(files),proposal({"setup.txt":"Install python"}) if defect=="partial" else proposal({})])
    monkeypatch.setattr(universal,"develop",dev)
    res=asyncio.run(w.run("case"))
    if defect=="demo":
        assert res.status=="qa_passed",res.message
        assert w.orders.verified_delivery("case").data
    else:
        blocked(w,res)


def test_constant_contract(monkeypatch):
    from agency import project_qa as qa
    from types import SimpleNamespace
    class Constant(Criteria):
        async def ask(self,payload,schema):
            plan=await super().ask(payload,schema)
            for c in plan["cases"]:
                c["expected_json"]='"OK"'
            plan["oracle"]="import json,sys\nprint(json.dumps(['OK' for _ in json.load(sys.stdin)]))"
            return plan
    monkeypatch.setattr(app_session,"Session",lambda *a:Constant())
    w=SimpleNamespace(model=None,project_runtime=ProjectPython(fuel=18_000_000_000))
    def check(desc):
        brief="Run python main.py. "+desc
        return asyncio.run(qa.reviewed_plan(w,brief,{},qa.derive(brief,{}),lambda:None))
    assert check("Always return OK regardless of input.")
    with pytest.raises(OrderError,match="Insufficient discrimination"):
        check("Double the input.")


@pytest.mark.skipif(__import__("os").getenv("AGENCY_TEST_ROOTLESS")!="1",reason="pinned WSL executor")
@pytest.mark.parametrize("defect",["good","stub","missing","id","error","database","file"])
def test_clean_effects(tmp_path,monkeypatch,defect):
    spec=dict(product="functional",effects=["database","file","client"],verification=dict(
        database=dict(path="items.db",table="items",column="value"),file=dict(path="copy.txt"),
        client=dict(endpoint="SERVICE_URL",path="/items",key="value")))
    w=scenario(tmp_path,"Run python main.py. HTTP client. POST stdin then print the returned ID.",spec,
               [(["python","main.py"],"sample","$response.id")])
    src="""import os,json,sys,sqlite3,urllib.request
from adapter import send
value=sys.stdin.read()
reply=send(value)
db=sqlite3.connect('items.db')
db.execute('create table items(value text)')
db.execute('insert into items values (?)',(value,))
db.commit()
open('copy.txt','w').write(value)
print(reply)
"""
    adapter="""import json,os,urllib.request,sys
def send(value):
    url=os.environ['SERVICE_URL']+'/items'
    body=json.dumps(dict(value=value)).encode()
    try:
        with urllib.request.urlopen(url,body) as r:
            return json.load(r)['id']
    except urllib.error.HTTPError:
        sys.exit(2)
"""
    if defect=="stub":
        adapter="def send(value): return 'fake'"
    elif defect=="missing":
        src=src.replace("reply=send(value)","reply='fake'")
    elif defect=="id":
        src=src.replace("print(reply)","print(value)")
    elif defect=="error":
        adapter=adapter.replace("sys.exit(2)","return 'ok'")
    elif defect=="database":
        src=src.replace("db.commit()","db.rollback()")
    elif defect=="file":
        src=src.replace(".write(value)",".write('old')")
    files={"main.py":src,"adapter.py":adapter,"README.md":"python main.py"}
    dev=AsyncMock(side_effect=[proposal(files,["python","-m","compileall","-q","."]),proposal({},["python","-m","compileall","-q","."])])
    monkeypatch.setattr(universal,"develop",dev)
    res=asyncio.run(w.run("case"))
    if defect=="good":
        assert res.status=="qa_passed",res.message
        assert w.orders.prepare_delivery("case",approved=True).is_file()
    else:
        blocked(w,res)
        assert dict(stub="REQUEST",missing="REQUEST",id="RESPONSE",error="ERROR",
                    database="DATABASE",file="FILE")[defect] in res.message,res.message


@pytest.mark.parametrize("failure",["repair","repeat","stop","quota","rpc","timeout","network","container"])
def test_draft_and_same_terminal(tmp_path,monkeypatch,failure):
    from agency.toolbox import Toolbox
    from agency.project_runtime import GuestError
    from agency.codex import CodexLimitError
    w=scenario(tmp_path,"Run python main.py",{},[(["python","main.py"],"",2)])
    calls=[]
    v1={"main.py":"print(1)"}
    v2={"main.py":"print(2)"}
    class Synthetic(Criteria):
        async def ask(self,payload,schema):
            if schema==universal.PLAN:
                calls.append("plan")
                return dict(criteria=["double"],strategy="single",workers=[])
            if "repair" in payload:
                assert self.tools.proc is marker
                calls.append("repair")
            else:
                calls.append("edit")
                if len(calls)==2:
                    self.tools.drafts.save_workspace(self.tools.checkpoint,v1)
                    if failure=="stop":
                        (tmp_path/"stop.flag").touch()
                        self.tools.guard()
                    if failure=="quota":
                        raise CodexLimitError("quota")
                    if failure in ("rpc","network","timeout","container"):
                        raise dict(rpc=CodexError,network=ConnectionError,timeout=TimeoutError,
                                   container=GuestError)[failure]("synthetic failure")
                else:
                    assert self.tools.tree==v1
                self.tools.proc=marker
            return dict(commands=[dict(argv=["python","main.py"],stdin="")],
                        finish=True,summary="done",limitations="")
    marker=object()
    async def close(self,*args):
        self.proc=None
    async def snapshot(self):
        if failure=="repeat" or failure=="repair" and calls[-1]!="repair":
            from agency.project_runtime import ExportError
            raise ExportError("Unsafe project path id=fixture")
        return v2
    monkeypatch.setattr(universal,"Session",lambda *args:Synthetic())
    monkeypatch.setattr(Toolbox,"snapshot",snapshot)
    monkeypatch.setattr(Toolbox,"__aexit__",close)
    monkeypatch.setattr(ContainerProject,"run_command",lambda *a:Run(0,"2",""))
    if failure=="quota":
        with pytest.raises(CodexLimitError):
            asyncio.run(w.run("case"))
    else:
        res=asyncio.run(w.run("case"))
        if failure=="repair":
            assert res.status=="qa_passed",res.message
            assert calls==["plan","edit","repair"]
            return
        blocked(w,res)
        if failure=="repeat":
            assert calls==["plan","edit","repair"]
            return
    if failure=="stop":
        (tmp_path/"stop.flag").unlink()
    res=asyncio.run(w.run("case"))
    assert res.status=="qa_passed",res.message
    assert calls==["plan","edit","edit"]


def test_row_loss():
    from agency.table_delivery import verify_rows
    from agency.project_runtime import GuestError
    table={"items":[["item"],["one"],["two"]]}
    assert verify_rows(table,None,None,2,"")==[]
    table["items"].pop()
    with pytest.raises(GuestError,match="row count"):
        verify_rows(table,None,None,2,"")


def test_route_no_fallback(tmp_path):
    w=scenario(tmp_path,"Run python main.py",{})
    w.universal=False
    res=asyncio.run(w.run("case"))
    blocked(w,res)
    assert "Universal" in res.message
    w.model.quota.assert_not_called()
