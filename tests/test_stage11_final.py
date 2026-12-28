import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
import pytest
from agency import codex, universal
from agency.project_runtime import source_text, GuestError
from agency.toolbox import Toolbox
from agency import project_qa, app_session
from types import SimpleNamespace


def test_qa_reconsiders(monkeypatch):
    calls=[]
    class QA:
        def __init__(self,*args): pass
        def open(self): return self
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def ask(self,prompt,schema):
            calls.append(prompt)
            return dict(uncertainties=["Outside scope"] if len(calls)==1 else [],
                        cases=[dict(criterion="test",entry="x.py",stdin=str(i),arguments=[],
                                    expected_json=str(i*2 if len(calls)==3 else i)) for i in range(3)],
                        oracle="test")
    async def compute(rt,tree,argv,data,guard):
        return SimpleNamespace(code=0,out=json.dumps([int(x['stdin'])*2 for x in json.loads(data)]))
    from agency import project_container
    import json
    monkeypatch.setattr(app_session,"Session",QA)
    monkeypatch.setattr(project_container,"run_checked",compute)
    plan=asyncio.run(project_qa.reviewed_plan(SimpleNamespace(model=None,project_runtime=None),
                     "double input",{},project_qa.derive("double input",{}),lambda:None))
    assert len(calls)==3 and plan["cases"][-1]["expected_json"]=="4"


def test_css():
    css = "body{margin:0} @media(max-width:600px){main{display:grid;gap:2rem}}"
    assert source_text("layout.css",css)==css
    page = f"<style>{css}</style><main>Example</main>"
    assert source_text("index.html",page)==page
    with pytest.raises(GuestError):
        source_text("index.html",page+"<script>password='sensitive'</script>")


def test_claim_binding():
    tool = object.__new__(Toolbox)
    fact = "North Museum opened in 1920."
    tool.pages = {"a":(fact,"digest")}
    tool.evidence = {}
    ok = dict(name="North Museum",fact=fact,url="a")
    assert tool.confirmed([dict(ok,url="b"),dict(ok,name="Other Museum"),
        dict(ok,fact=fact.replace("1920","1930")),ok,ok]) == [dict(ok,sha256="digest")]


def test_claim_block_binding():
    from agency.discovery import extract
    tool = object.__new__(Toolbox)
    tool.evidence = {}
    name = "Северный музей"
    fact = "Музей был основан в 1920 году."
    html = f"<p>Другой раздел</p><h2>{name}</h2><p>{fact}</p><h2>Южный музей</h2><p>Музей открыт в 1930 году.</p>"
    text = extract(html.encode(),blocks=True)
    tool.pages = {"a":(text,"digest")}
    row = dict(name=name, fact=fact, url="a")
    assert not tool.confirmed([dict(row,fact="Музей открыт в 1930 году."),
                               dict(row,fact=fact.replace("1920","1921")),
                               dict(row,name="Южный музей")])
    assert tool.confirmed([row]) == [dict(row,sha256="digest")]
    assert tool.evidence["a"]["quote"] == name + "\n" + fact
    tool.pages.clear()
    tool.passages = {"a":([text],"digest")}
    assert tool.confirmed([row])
    assert not tool.confirmed([dict(row,url="b")])


def test_fake_risk():
    job = dict(tier=6,paths=["a.py","b.py"],depends=[],justification=
               "Concurrent transaction risk orange football unrelated cosmic adventure yellow banana sunflower")
    assert not universal.escalation(job,{"last":{}})


def test_four_copies(tmp_path):
    roots = [Path(line[9:]) for line in subprocess.check_output(
        ["git","worktree","list","--porcelain"],text=True).splitlines()
             if line.startswith("worktree ") and Path(line[9:]).is_dir()]
    script = """import asyncio, sys
sys.path.insert(0,sys.argv[2])
import codex
async def run():
    async with codex.Codex('.').host_slot():
        print('held',flush=True)
        if not sys.argv[1]=='3':
            sys.stdin.readline()
asyncio.run(run())"""
    children=[]
    try:
        for i in range(4):
            folder=tmp_path/str(i)
            folder.mkdir()
            shutil.copyfile(codex.__file__,folder/'codex.py')
            p=subprocess.Popen([sys.executable,'-I','-B','-c',script,str(i),str(folder)],
                               cwd=roots[i] if i<len(roots) else folder,stdin=-1,stdout=-1)
            children.append(p)
            if i<3:
                assert p.stdout.readline().strip()==b'held'
        with pytest.raises(subprocess.TimeoutExpired):
            p.wait(.55)
        children[0].kill()
        children[0].wait()
        assert p.communicate(timeout=5)[0].strip()==b'held'
    finally:
        for p in children:
            p.kill()
            p.wait()
