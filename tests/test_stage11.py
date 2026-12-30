import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from agency import universal as u
from agency.codex import authorize, CodexError, CodexLimitError, Codex
from agency.dag import RuntimeJournal, TaskDAG
from agency.discovery import verify_hits
from agency.store import Store
from agency.workspace import ContainerProject, IMAGE, perform
from agency.wasm import GuestError


@pytest.mark.parametrize("effort", [None, "", "xhigh", "max", "ultra", "persistent", "HIGH"])
def test_ceiling(effort):
    with pytest.raises(CodexError):
        authorize("gpt-6.3-astra", effort)
    with pytest.raises(CodexError):
        authorize("unknown", "low")
    with pytest.raises(CodexError):
        authorize("gpt-6.3-astra", "high")
    assert authorize("gpt-6.2-sol", "high") == u.TIERS[-1]


def job(path):
    return dict(specialty="numerics", assignment="module", tier=0, skills=[],
                paths=[path], depends=[], justification="simple")


def test_plan_rejects_collisions_cycles_and_tiers():
    for jobs in ([job("A.py"),job("a.py")], [dict(job("a.py"),depends=[0])],
                 [dict(job("a.py"),tier=-1)], [dict(job("a.py"),tier=9)],
                 [dict(job("a.py"),skills=["../secrets"])], [job("../a.py")], [job("a.py")]*9):
        with pytest.raises((CodexError,ValueError,GuestError)):
            u.validate_plan(dict(criteria=["test"], workers=jobs))


def test_no_host_or_stopped_execution():
    runtime = ContainerProject(IMAGE,wsl=True)
    def stopped():
        raise InterruptedError
    with pytest.raises(InterruptedError):
        asyncio.run(perform(runtime,{}, {},stopped))
    with pytest.raises(GuestError):
        asyncio.run(perform(object(),{}, {},lambda:None))


def test_match_primary_source(monkeypatch):
    from agency.research import PublicResearch
    monkeypatch.setattr(PublicResearch,"fetch",lambda *_:(None,"digest",b"<p>verified public material</p>"))
    hits = [{"url":"https://example.org","quote":"verified public material"},
            {"url":"https://wrong.org","quote":"fabricated public material"}]
    assert list(verify_hits(hits,lambda:None)) == ["https://example.org"]


def test_swarm_stop_restart_and_quota(tmp_path, monkeypatch):
    path = tmp_path/"dry.db"
    calls, sessions = [], []
    class FakeSession:
        def __init__(self,model,pair,guard,reason):
            self.pair = pair
        @asynccontextmanager
        async def open(self):
            sessions.append(self)
            yield self
        async def ask(self,payload,schema):
            if schema == u.PLAN:
                calls.append("plan")
                return dict(strategy="split",criteria=["test"],workers=[job("a.py"),job("b.py")])
            paths = payload["assignment"].get("paths")
            name = paths[0] if paths else "lead"
            calls.append(name)
            if name == "b.py" and calls.count(name)==1:
                raise CodexLimitError("quota")
            if not paths:
                assert set(payload["files"]) == {"a.py","b.py"}
            else:
                assert not payload["files"]
            return dict(edits=[dict(path=name,text="print(1)",delete=False)] if paths else [],
                        commands=[dict(argv=["python","a.py"],stdin="")],cases=[],
                        finish=True,summary="tested",limitations="")
    async def quota():
        return {"quota":{"primary":{"used_percent":10}}}
    async def tool(runtime,tree,action,guard):
        return u.edit(tree,action["edits"]),{"commands":[{"exit":0}]}
    monkeypatch.setattr(u,"Session",FakeSession)
    monkeypatch.setattr(u,"perform",tool)
    def resume():
        store = Store(path,simulation=True)
        journal = RuntimeJournal(store)
        worker = SimpleNamespace(store=store,dag=TaskDAG(journal),project_runtime=SimpleNamespace(tools="test"),
            model=SimpleNamespace(journal=journal,quota=quota,concurrency=3))
        return asyncio.run(u.develop(worker,"order/revision","example",{}, {},lambda:None))
    with pytest.raises(CodexLimitError):
        resume()
    assert len(resume()["edits"]) == 2
    assert len(resume()["edits"]) == 2
    assert sorted(calls) == ["a.py","b.py","b.py","lead","plan"]
    assert len(set(sessions)) == 5


def test_credit_guard(monkeypatch):
    model = Codex(".")
    async def login():
        return True
    async def quota():
        return {"subscription_only":False,"limit_reached":False,"quota":{"primary":{"used_percent":1}}}
    monkeypatch.setattr(model,"quota",quota)
    monkeypatch.setattr(model,"check_login",login)
    with pytest.raises(CodexLimitError):
        asyncio.run(model.run("simple","test",{}))


def test_greenfield_stop_qa_and_resume(tmp_path, monkeypatch):
    from agency.intelligent import IntelligentOrders
    from agency.orders import OrderExecutor
    from agency.project_runtime import Run
    db = Store(tmp_path/"trial.db", simulation=True)
    orders = OrderExecutor(tmp_path/"orders",db)
    orders.create("probe","node index.js 2 -> {\"n\":2}",{"kind":"technical_project","greenfield":True})
    calls = []
    model = Codex("skills")
    async def quota():
        return {"subscription_only":True, "quota":{"primary":{"used_percent":1}}, "limit_reached":False}
    async def proposal(*args, **kwargs):
        assert "hidden" not in repr(args[1:])
        calls.append(1)
        return dict(edits=[dict(path="index.js",text="console.log(2)",delete=False)],
                    commands=[dict(argv=["node","index.js","2"],stdin="")],summary="ok",limitations="")
    observed = []
    def run(self,tree,argv,stdin):
        observed.append(stdin)
        return Run(0,'{"n":2}',"")
    monkeypatch.setattr(model,"quota",quota)
    monkeypatch.setattr(u,"develop",proposal)
    monkeypatch.setattr(ContainerProject,"run_command",run)
    flow = IntelligentOrders(orders,model,None,tmp_path/"lib",universal=True,
        project_runtime=ContainerProject(IMAGE,wsl=True),
        project_checks={"probe":[(["node","index.js","2"],"hidden",{"n":2})]})
    flag = tmp_path/"stop.flag"
    flag.touch()
    assert asyncio.run(flow.run("probe")).status == "needs_review" and not calls
    flag.unlink()
    assert asyncio.run(flow.run("probe")).status == "qa_passed"
    assert "hidden" in observed and observed.count("") >= 2
    assert asyncio.run(flow.run("probe")).status == "qa_passed" and len(calls) == 1
