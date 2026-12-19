import asyncio
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from agency.codex import Codex, CodexResult, official_limit
from agency.intelligent import IntelligentOrders
from agency.orders import OrderError, OrderExecutor
from agency.project_container import ContainerProject
from agency.project_runtime import ProjectPython, edit, pack, unpack
from agency.store import Store
from agency.wasm import GuestError


@pytest.fixture(scope="module")
def runtime():
    return ProjectPython(fuel=18_000_000_000)


@pytest.mark.parametrize("name", ["../outside.py", "x/../../b.py", "C:/home.py", "a\\b.py",
                                  ".env", "NUL.py", "a.py:meta.py", "/foo.py", ".git/config.py"])
def test_archive_rejects_unsafe_names(name):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr(name, "input")
    # zipfile normalises Windows separators on write. Retain the actual hostile ZIP bytes.
    data = buf.getvalue()
    if "\\" in name:
        data = data.replace(b"a/b.py", b"a\\b.py")
    with pytest.raises(GuestError):
        unpack(data)


def test_no_secrets_or_aliases():
    for tree in ({"A.py":"1", "a.py":"2"}, {"x.py":"1","x.py/a.py":"2"},
                 {"config.py":"password = 'synthetic-test'"}, {"a.md":"a"*120001}):
        with pytest.raises(GuestError):
            pack(tree)


def test_isolated_commands(runtime, tmp_path, monkeypatch):
    monkeypatch.setenv("STAGE5_PRIVATE", "canary")
    paths = []
    for name in (".env", "other/input/source.csv", "personal/home.txt", "profile/Default/Cookies",
                 "telegram/session", "state/database.sqlite3"):
        p = tmp_path/name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("canary")
        paths.extend([str(p), p.as_posix(), "../"+name, "/project/../"+name])
    code = """import os,sys
from dep import value
assert value == 17
assert 'STAGE5_PRIVATE' not in os.environ
for p in sys.stdin.read().splitlines():
    try: open(p).read()
    except OSError: continue
    raise AssertionError
try: open("entry.py","w")
except OSError: print("isolated")
else: raise AssertionError
"""
    tree = {"entry.py":code,"vendor/dep.py":"value = 17","obsolete.py":"pass"}
    updated = edit(tree,[dict(path="obsolete.py", delete=True, text=""),
                         dict(path="nested/a.py", delete=False, text="")])
    assert "obsolete.py" not in updated and "nested/a.py" in unpack(pack(updated))
    run = runtime.run_command(updated, ["python","entry.py"], "\n".join(paths))
    assert (run.code, run.out) == (0,"isolated\n"), run.err
    with pytest.raises(GuestError):
        runtime.run_command(tree, ["powershell","test"])
    with pytest.raises(GuestError):
        ContainerProject("python:latest")


def test_only_official_quota_blocks_in_either_mode():
    journal = SimpleNamespace(store=SimpleNamespace(simulation=True))
    model = Codex(".",journal=journal,trial_primary_reserve=False)
    q = {"quota":{"primary":{"used_percent":76},"secondary":{"used_percent":20}}}
    assert model.reserved_windows(q) == []
    journal.store.simulation = False
    assert not model.reserved_windows(q) and not official_limit(q)[0]
    journal.store.simulation = True
    q["quota"]["secondary"]["used_percent"] = 70
    assert not model.reserved_windows(q) and not official_limit(q)[0]
    q["quota"]["primary"].update(used_percent=100,resets_at=None)
    assert official_limit(q)[0]


def test_actual_qa_retry_restart_and_stop(tmp_path,runtime):
    db = Store(tmp_path/"trial.db",simulation=True)
    orders = OrderExecutor(tmp_path/"orders",db)
    home = orders.create("probe","Public request",{"kind":"technical_project"})
    (home/"input/project.zip").write_bytes(pack({"app.py":"print(0)"}))
    assert orders.uses_intelligence("probe")
    assert "Developer" in orders.required_roles("probe")

    class Sequence:
        calls = 0

        async def run(self,task,prompt,schema):
            assert "private-vector" not in prompt
            self.calls += 1
            change = dict(path="app.py",text=f"print({self.calls})",delete=False)
            result = dict(edits=[change],commands=[dict(argv=["python","app.py"],stdin="")],
                          summary="Success claimed",limitations="")
            return CodexResult(result,"fixture","low",0,{})

    m = Sequence()
    def attempt():
        flow = IntelligentOrders(orders,m,None,tmp_path/"library",project_runtime=runtime,
                                 project_checks={"probe":[(["python","app.py"],"private-vector",2)]})
        return asyncio.run(flow.run("probe"))
    flag = tmp_path/"stop.flag"
    flag.touch()
    assert attempt().status == "needs_review" and not m.calls
    flag.unlink()
    assert attempt().status == "qa_passed" and m.calls == 2
    assert attempt().status == "qa_passed" and m.calls == 2
    assert unpack(orders.verified_delivery("probe").data)["app.py"] == "print(2)"
    (home/"output/project.zip").write_bytes(b"tampered")
    with pytest.raises(OrderError):
        orders.verified_delivery("probe")


RANGE_BRIEF = ("Run python main.py --from A --to B. Return JSON with keys sum. "
               "Sum all integers from A to B inclusive. 1 to 3 gives 6, 4 to 6 gives 15.")


class RangeFixture:
    def __init__(self, constant, vectors):
        self.constant, self.vectors = constant, vectors

    async def run(self, task, prompt, schema):
        from agency.project_qa import PLAN
        if schema == PLAN:
            data = dict(uncertainties=[], cases=[
                dict(criterion="range", entry="main.py", arguments=["--from", str(a), "--to", str(a+2)],
                     stdin="", expected_json='{"sum":%d}' % total) for a, total in self.vectors])
        else:
            source = ("print('{\"sum\":6}')" if self.constant else
                      "import sys,json\nprint(json.dumps(dict(sum=sum(range(int(sys.argv[2]),int(sys.argv[4])+1)))))")
            data = dict(summary="candidate", limitations="", edits=[dict(path="main.py", delete=False, text=source)],
                        commands=[dict(argv=["python", "main.py", "--from", "1", "--to", "3"], stdin="")])
        return CodexResult(data, "offline", "low", 0, {})


@pytest.mark.parametrize("constant,vectors,passed", [
    (True, [(1, 6), (4, 6), (8, 6)], False),
    (True, [(1, 6), (4, 15), (8, 27)], False),
    (False, [(1, 6), (4, 6), (8, 6)], False),
    (True, [(1, 6), (2, 6), (8, 6)], False),
    (False, [(1, 6), (4, 15), (8, 27)], True),
    (False, [(1, 6), (2, 9), (8, 27)], True),
])
def test_customer_examples(tmp_path, runtime, constant, vectors, passed):
    import json
    orders = OrderExecutor(tmp_path / "orders", Store(tmp_path / "test.db"))
    orders.store.update(mode="full_auto", mvp_verified=True)
    home = orders.create("range", RANGE_BRIEF, {"kind": "technical_project"})
    (home / "input/project.zip").write_bytes(pack({"main.py": "print(0)"}))
    flow = IntelligentOrders(orders, RangeFixture(constant, vectors), None, tmp_path / "library",
                             full_auto=True, project_runtime=runtime)
    result = asyncio.run(flow.run("range"))
    if passed:
        assert result.status == "qa_passed", result.message
        report = json.loads(result.qa_report.read_bytes())
        assert report["qa"]["checks"] == [True] * (3 if vectors[1][0] == 4 else 4)
        assert orders.verified_delivery("range").name == "project.zip"
    else:
        assert result.status == "needs_review", result.status
        with pytest.raises(OrderError):
            orders.verified_delivery("range")


def test_explicit_customer_cli_oracles():
    from agency.project_qa import derive, check_coverage
    files = {"main.py": "print(0)"}
    brief = 'python main.py 8 10 -> {"total":27}'
    explicit = derive(RANGE_BRIEF + " 8–10 → 27.", files)
    assert [value for _, _, value in check_coverage([], explicit)] == [{"sum": 6}, {"sum": 15}, {"sum": 27}]
    contract = derive(brief, files)
    assert check_coverage([], contract) == [(["python", "main.py", "8", "10"], "", {"total": 27})]
    with pytest.raises(OrderError, match="Conflicting customer"):
        check_coverage([], derive(brief + ' python main.py 8 10 -> {"total":6}', files))
    with pytest.raises(OrderError, match="contradicts"):
        check_coverage([(["python", "main.py", "--from", "4", "--to", "6"], "", {"sum": 6})],
                       derive(RANGE_BRIEF, files))


def test_rootless_production_route(tmp_path):
    import json
    import os
    from agency.assessment import execution_spec
    from agency.engine import Agency
    from agency.project_container import IMAGE, image_ready

    if os.environ.get("AGENCY_TEST_ROOTLESS") != "1":
        pytest.skip("Requires the pinned local rootless Docker image")
    assert image_ready()
    store = Store(tmp_path / "test.db")
    store.update(mode="full_auto", mvp_verified=True)
    orders = OrderExecutor(tmp_path / "orders", store)
    runtime = ContainerProject(IMAGE, wsl=True)
    model = RangeFixture(False, [(1, 6), (4, 15), (8, 27)])
    flow = IntelligentOrders(orders, model, None, tmp_path / "library", full_auto=True, project_runtime=runtime)
    agency = Agency(store, [], orders=orders, intelligent=flow, external_writes=False,
                    stop_file=tmp_path / "stop.flag")
    agency.container_ready = True
    brief = RANGE_BRIEF + " 8 to 10 gives 27."
    spec = execution_spec(agency, brief, ["source.zip"])
    assert spec["kind"] == "technical_project"
    home = orders.create("docker-range", brief, spec)
    (home / "input/source.zip").write_bytes(pack({"main.py": "print(0)"}))
    assert agency.enqueue_order("docker-range")
    assert asyncio.run(agency.process_batch())
    assert store.query("SELECT state,attempts FROM tasks") == [{"state": "done", "attempts": 1}]
    report = json.loads((home / "qa/result.json").read_bytes())
    assert report["tests"][0]["exit"] == 0 and report["qa"]["checks"] == [True] * 3
    artifact = orders.verified_delivery("docker-range")
    assert artifact.checksum == report["qa"]["artifact"]
    print("production Docker", IMAGE, "checks", report["qa"]["checks"], artifact.name, artifact.checksum)


def test_rootless_wait_retries_only_read_and_rejects_root(monkeypatch):
    from agency import project_container as docker
    monkeypatch.setenv("SystemRoot", "C:/Windows")
    replies = iter([SimpleNamespace(returncode=1), SimpleNamespace(returncode=0, stdout=b'["name=rootless"]'),
                    SimpleNamespace(returncode=0, stdout=b'["name=seccomp"]')])
    calls = []

    def probe(command, **kwargs):
        assert command == docker.wsl_cli() + ["info", "--format", "{{json .SecurityOptions}}"]
        calls.append(command)
        return next(replies)

    monkeypatch.setattr(docker.subprocess, "run", probe)
    monkeypatch.setattr(docker, "sleep", lambda seconds: None)
    assert docker.ready_wsl_cli() == docker.wsl_cli()
    assert len(calls) == 2
    with pytest.raises(GuestError, match="rootless"):
        docker.ready_wsl_cli()
