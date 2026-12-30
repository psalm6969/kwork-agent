import asyncio
import json
import os
import subprocess
import sys
import pytest

from agency import codex, project_qa, universal
from agency.project_flow import check_result
from agency.project_runtime import Run,WIDE,pack,unpack
from agency.orders import OrderError


def test_customer_stdio_is_independent():
    contract = project_qa.derive('CLI stdin: abcd\nstdout: dcba',{'flip.py':''})
    vector = (["python","flip.py"],"abcd","dcba")
    assert project_qa.check_coverage([],contract) == [vector]
    with pytest.raises(OrderError):
        project_qa.check_coverage([(vector[0],vector[1],"wrong")],contract)
    assert check_result(Run(0,"dcba\n",""),"dcba")
    assert not check_result(Run(0,"other",""),"dcba")


def test_xlsx_evidence_integrity():
    from agency.discovery import evidence_workbook
    from agency.wasm import GuestError
    rows = {"https://example.org":dict(quote="=untrusted formula",sha256="a"*64)}
    book = evidence_workbook(rows)
    tree = {"index.js":"console.log(123)"}
    data = pack(tree,evidence=book)
    assert unpack(data,evidence=book)==tree
    with pytest.raises(GuestError):
        unpack(data,evidence=book+b"!")


def test_search_recovery_beyond_three(monkeypatch):
    from agency.discovery import verify_hits,PublicResearch,ResearchError
    def fetch(self,url):
        if "four" not in url:
            raise ResearchError("timeout")
        return None,"digest",b"<p>Some public information</p>"
    monkeypatch.setattr(PublicResearch,"fetch",fetch)
    hits = [dict(url="https://example.org/"+suffix,quote="Some public information")
            for suffix in ("one","two","three","four")]
    assert list(verify_hits(hits,lambda:None)) == [hits[-1]["url"]]


def test_escalation():
    job = dict(paths=["a.py","b.py"],tier=6,justification=".",depends=[],skills=[])
    with pytest.raises(codex.CodexError):
        universal.validate_plan(dict(criteria=["ok"],workers=[job]))
    job.update(justification="Concurrent updates across both files risk silent corruption of persistent customer financial records")
    with pytest.raises(codex.CodexError):
        universal.validate_plan(dict(criteria=["ok"],workers=[job]))
    job["tier"] = 4
    assert universal.validate_plan(dict(criteria=["ok"],workers=[job])) == (0,)


@pytest.mark.parametrize("event",[
    {"type":"model.rerouted","to_model":"future"},
    {"method":"model/rerouted","params":{"toModel":"future"}},
    {"type":"turn.started","model":"gpt-6.3-astra","effort":"max"}])
def test_reroute(event):
    audit = dict(requested_model="gpt-6.3-astra",requested_effort="high")
    with pytest.raises(codex.CodexError):
        codex.routing_event(event,audit)
    assert audit["blocked"]


def test_shared_slots(tmp_path,monkeypatch):
    monkeypatch.setattr(codex,"CODEX_SLOTS",tmp_path)
    async def run():
        active = peak = 0
        async def work(i):
            nonlocal active,peak
            async with codex.Codex('.',slot_dir=tmp_path/str(i)).host_slot():
                active+=1
                peak=max(active,peak)
                await asyncio.sleep(.04)
                active-=1
        await asyncio.gather(*(work(i) for i in range(7)))
        assert peak==3
        with pytest.raises(RuntimeError):
            async with codex.Codex('.',concurrency=1).host_slot():
                raise RuntimeError
        async with asyncio.timeout(1),codex.Codex('.',concurrency=1).host_slot():
            pass
    asyncio.run(run())


def test_slot_crash(tmp_path,monkeypatch):
    monkeypatch.setattr(codex,"CODEX_SLOTS",tmp_path)
    code = """from agency import codex
import asyncio,os,pathlib
async def main():
    codex.CODEX_SLOTS=pathlib.Path(%r)
    async with codex.Codex('.',concurrency=1).host_slot():
        os._exit(7)
asyncio.run(main())""" % str(tmp_path)
    assert subprocess.run([sys.executable,"-B","-c",code],timeout=10).returncode==7
    async def after():
        async with asyncio.timeout(1),codex.Codex('.',concurrency=1).host_slot():
            pass
    asyncio.run(after())


def test_wide_is_scoped():
    token=WIDE.set(True)
    try:
        src={f"features/test{i}.ts":"// source\n"*200 for i in range(110)}
        assert unpack(pack(src)) == src
    finally:
        WIDE.reset(token)


def test_stop_active_model(monkeypatch,tmp_path):
    monkeypatch.setattr(codex,"CODEX_SLOTS",tmp_path)
    c=codex.Codex('.',concurrency=1)
    flag=tmp_path/"stop.flag"
    started=asyncio.Event()
    ended=asyncio.Event()
    async def wait(*args,**kwargs):
        started.set()
        try:
            await asyncio.sleep(20)
        finally:
            ended.set()
    def guard():
        if flag.exists():
            raise codex.CodexError("STOP")
    monkeypatch.setattr(c,"_run",wait)
    monkeypatch.setattr(c,"guard",guard)
    async def main():
        task=asyncio.create_task(c.run("simple","",{}))
        await asyncio.wait_for(started.wait(),1)
        flag.touch()
        with pytest.raises(codex.CodexError):
            await asyncio.wait_for(task,2)
        assert ended.is_set()
        async with asyncio.timeout(1),c.host_slot():
            pass
        with pytest.raises(codex.CodexError):
            await c.run("simple","",{})
    asyncio.run(main())
