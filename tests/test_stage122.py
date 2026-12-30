import asyncio
import json
from pathlib import Path

import pytest

from agency.codex import Codex, official_limit
from agency.codex_probe import classify, limits
from agency.source_archive import SourceArchive
from agency.store import Store
from agency.research import ResearchError


def test_probe_states():
    assert classify("failed to initialize sqlite state runtime: unable to open database file") == "sqlite_open"
    assert classify("error sending request for url (https://example.org/)")=="network_error"
    assert classify("401 Unauthorized")=="auth_error"
    assert limits({})["status"]=="unavailable"
    bucket={"primary":{"usedPercent":12},"credits":{"hasCredits":False,"unlimited":False}}
    assert limits(bucket)["status"]=="available"
    assert limits({**bucket,"credits":{"hasCredits":True}})["status"]=="subscription_unverified"
    bucket["primary"]["usedPercent"]=100
    assert official_limit(limits(bucket))[0]


@pytest.mark.parametrize('failures', [1, 3])
def test_probe_reuse_and_notifications(monkeypatch, failures):
    from agency import codex_probe
    model=Codex("skills")
    starts=[]
    reads=[]
    class Fake:
        pid=123
        returncode=None
        def __init__(self):
            self.stdin=self.stdout=self.stderr=self
            self.out=[]
        def write(self,raw):
            msg=json.loads(raw)
            if "id" not in msg:
                return
            response={"id":msg["id"],"result":{}}
            if msg["method"]=="account/rateLimits/read":
                reads.append(1)
                if len(reads)<=failures:
                    response={"id":msg["id"],"error":{"code":-32603,"message":"error sending request SECRET"}}
                else:
                    response["result"]={"rateLimits":{"primary":{"usedPercent":12},
                                    "credits":{"hasCredits":False,"unlimited":False}}}
            self.out.append(json.dumps(response).encode())
        async def readline(self):
            return self.out.pop(0)
        async def read(self,n):
            return b""
        async def drain(self):
            pass
        def close(self):
            self.returncode=0
        async def wait(self):
            return 0
    async def launch(*a,**kw):
        starts.append(1)
        return Fake()
    monkeypatch.setattr(codex_probe.asyncio,"create_subprocess_exec",launch)
    monkeypatch.setattr(codex_probe,"command",lambda:["fake"])
    async def check():
        async with model.probe_scope():
            assert (await model.quota())["status"]=="available"
            assert (await model.quota())["status"]=="available"
            assert len(reads)==failures+1
            model.notification({"method":"account/updated"})
            assert (await model.quota())["status"]=="available"
            assert len(reads)==failures+2 and len(starts)==(1 if failures==1 else 2)
            model.notification({"method":"account/rateLimits/updated","params":{"rateLimits":{"primary":{"usedPercent":100}}}})
            assert (await model.quota())["status"]=="exhausted"
        assert model._probe is None
        assert "SECRET" not in str(model.diagnostics)
    asyncio.run(check())


def test_workspace_and_evidence_resume(tmp_path):
    db=Store(tmp_path/"sandbox.sqlite",simulation=True)
    archive=SourceArchive(db,"a")
    archive.save_workspace("task",{"a.py":"print(4)"})
    other=SourceArchive(db,"b")
    assert other.workspace("task") is None
    assert SourceArchive(db,"a").workspace("task")=={"a.py":"print(4)"}
    db.write("UPDATE public_workspace SET snapshot=?", (b"{}",))
    with pytest.raises(ResearchError):
        archive.workspace("task")

def test_launch_consumes_fresh_preflight_once(monkeypatch, tmp_path):
    import time
    model = Codex(tmp_path)
    reads = []
    async def inspect(**kw):
        reads.append(1)
        return dict(subscription_only=True, limit_reached=False,
                    quota={"primary":{"used_percent":5,"resets_at":time.time()+300}})
    async def login():
        return True
    async def invoke(args, **kw):
        Path(args[args.index("--output-last-message")+1]).write_text("{}", encoding="utf8")
        return 0, b"", b""
    monkeypatch.setattr(model,"check_login",login)
    monkeypatch.setattr(model,"inspect",inspect)
    monkeypatch.setattr(model,"_invoke",invoke)

    async def check():
        await model.quota()
        await model.run("simple","fixture",{})
        assert len(reads)==1
        await model.run("simple","fixture",{})
        assert len(reads)==2
    asyncio.run(check())
