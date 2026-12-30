import ast
import io
import json
import tarfile

import pytest

from agency.container_check import context
from agency.project_container import _BOOT, wsl_cli
from agency.project_qa import derive, compile_plan, matches_schema
from agency.project_runtime import source_text, GuestError
from agency.project_trials import WEB, BRIEF_WEB, LEDGER, BRIEF_LEDGER
from agency.privacy import has_credentials
from agency.orders import OrderError


@pytest.mark.parametrize("src", [
    "items = data[start:start + size]",
    "x = y[начало:конец] + y[lo:hi]  # keep",
    "x = {'count': value}",
    "ids = [row['id'] for row in rows]",
    "names = ['one', 'two']",
    "args = ['main.py', str(number)] + sys.argv[1:]",
])
def test_python_structure(src):
    result = source_text("main.py", src)
    assert not has_credentials(result)
    assert ast.dump(ast.parse(src)) == ast.dump(ast.parse(result))
    assert result == source_text("main.py", result)


@pytest.mark.parametrize("secret", [
    "password='synthetic'", "settings={'token': private}", "x = data[secret:end]",
    "x = {'name':'password','value':'synthetic'}", "# Authorization: Bearer hidden1234",
    "y = '-----BEGIN PRIVATE KEY-----'", "x = {'cookie':value}",
])
def test_no_secret_exception(secret):
    with pytest.raises(GuestError):
        source_text("file.py", "x = y[start:stop]\n" + secret)


def test_non_code_unchanged():
    with pytest.raises(GuestError):
        source_text("config.txt", "data[start:finish]")


def test_contract_from_brief():
    plan = derive(BRIEF_WEB.replace("20.", "42."), WEB)
    assert plan["protected"] == ["request.py"]
    assert plan["json_keys"] == ["total", "ids"]
    assert plan["boundary"][0][0][-1].endswith("?size=43")
    assert plan["boundary"][0][2]["status"] == 400
    ledger = derive(BRIEF_LEDGER, LEDGER)
    assert ledger["protected"] == ["main.py"]
    assert not matches_schema(ledger["json_keys"], {"cents":{}})
    assert matches_schema(ledger["json_keys"], {"cents":{},"duplicates":0,"invalid":0})


def test_qa_data_only():
    cases = [dict(criterion="response",entry="main.py",arguments=[],stdin=str(n),expected_json=json.dumps(n))
             for n in range(3)]
    assert len(compile_plan(dict(cases=cases,uncertainties=[]),LEDGER))==3
    with pytest.raises(OrderError):
        compile_plan(dict(cases=cases,uncertainties=["unknown"]),LEDGER)
    cases[0]["entry"] = "../other.py"
    with pytest.raises(OrderError):
        compile_plan(dict(cases=cases,uncertainties=[]),LEDGER)


def test_build_context_no_checkout_or_state(monkeypatch):
    with tarfile.open(fileobj=io.BytesIO(context())) as archive:
        assert set(archive.getnames())=={"Dockerfile","packages.py"}
    monkeypatch.setenv("SystemRoot","C:/Windows")
    assert wsl_cli()[-1]=="unix:///run/user/1000/docker.sock"
    compile(_BOOT,"container","exec")


def test_derived_qa_rejects_unrelated_or_ambiguous_answer():
    from agency.project_qa import check_coverage, strict_json
    contract = derive(BRIEF_WEB, WEB)
    health = (["python", "request.py", "/health"], "", {"status":200,"body":{"ok":True}})
    with pytest.raises(OrderError):
        check_coverage([health, *contract["boundary"]], contract)
    with pytest.raises(ValueError):
        strict_json('{"total":13,"total":0}')
    check_coverage([health, (["python","request.py","/api/products?q=x"], "",
                    {"status":200,"mime":"application/json","body":{"ids":[],"total":0}})], contract)


def test_nested_source_strict_ast():
    src = "result = [{'qty': x} for x in rows[lo:hi]]"
    assert ast.dump(ast.parse(src)) == ast.dump(ast.parse(source_text("a.py", src)))
    with pytest.raises(GuestError):
        source_text("a.py", "result = [{'qty': password} for x in rows[lo:hi]]")


def test_project_auto_qa_without_owner_vectors(tmp_path):
    """Protocol test only. Model replies are local fixtures. Actual execution uses WASI."""
    import asyncio
    from agency.codex import CodexResult
    from agency.intelligent import IntelligentOrders
    from agency.orders import OrderExecutor
    from agency.project_runtime import pack
    from agency.store import Store
    from agency.project_qa import PLAN

    class Fixture:
        calls = []

        async def run(self, task, prompt, schema):
            self.calls.append(task)
            if schema == PLAN:
                assert "JSON with keys square" in prompt
                data = dict(uncertainties=[], cases=[
                    dict(criterion="private check",entry="main.py",arguments=[str(i)],stdin="",
                         expected_json=json.dumps({"square":i*i})) for i in (0, -7, 12)])
            else:
                assert "private check" not in prompt and "expected_json" not in prompt
                data = dict(summary="candidate",limitations="",commands=[
                    dict(argv=["python","main.py","3"],stdin="")],
                    edits=[dict(path="main.py",delete=False,
                                text="import json,sys\nprint(json.dumps(dict(square=int(sys.argv[1])**2)))")])
            return CodexResult(data,"fixture","low",0,{})

    store = Store(tmp_path/"test.db", simulation=True)
    orders = OrderExecutor(tmp_path/"orders",store)
    home = orders.create("work","Read integer argv[1]. Return JSON with keys square.", {"kind":"technical_project"})
    (home/"input/project.zip").write_bytes(pack({"main.py":"print(0)"}))
    model = Fixture()
    for provider in (model,None):
        worker = IntelligentOrders(orders,provider,None,tmp_path/"library")
        result = asyncio.run(worker.run("work"))
        assert result.status == "qa_passed", result.message
        report = json.loads(result.qa_report.read_bytes())
        assert report["qa"]["checks"] == [True]*3
    assert model.calls == ["simple","execution"]


def test_offline_context_only_pinned_packages(tmp_path, monkeypatch):
    import hashlib
    from containers.executor import packages
    data = b"fixture-wheel"
    name = "example.whl"
    monkeypatch.setattr(packages, "PACKAGES", [
        ("https://example.invalid/" + name, "sha256", hashlib.sha256(data).hexdigest())])
    (tmp_path / ".env").write_text("synthetic")
    path = tmp_path / name
    path.write_bytes(data)
    with tarfile.open(fileobj=io.BytesIO(context(tmp_path)), mode="r:gz") as archive:
        assert set(archive.getnames()) == {"Dockerfile", "packages.py", "wheels/" + name}
        assert archive.extractfile("wheels/" + name).read() == data
    path.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="digest mismatch"):
        context(tmp_path)


def test_qa_billing_requires_observable_refund_and_rejection():
    from agency.project_qa import check_coverage
    contract = derive("Implement billing. Handle refunds and reject invalid IDs.", LEDGER)
    cases = [dict(criterion="refund and reject invalid IDs", entry="main.py", arguments=["health", str(n)],
                  stdin="", expected_json='{"ok":true}') for n in range(3)]
    checks = compile_plan(dict(cases=cases, uncertainties=[]), LEDGER)
    with pytest.raises(OrderError, match="refund, reject_id"):
        check_coverage(checks, contract)
    checks[0] = (["python", "main.py", "refund", "--id", "123"], "", {"balance": 42})
    with pytest.raises(OrderError, match="reject_id"):
        check_coverage(checks, contract)
    checks[1] = (["python", "main.py"], '{"id":"bad"}', {"ok": True})
    with pytest.raises(OrderError, match="reject_id"):
        check_coverage(checks, contract)
    checks[1] = (["python", "main.py"], '{"id":"bad"}', {"error": "invalid id"})
    check_coverage(checks, contract)
    checks[0] = (["python", "main.py", "refund"], "", {"ok": True})
    with pytest.raises(OrderError, match="refund"):
        check_coverage(checks, contract)


def test_qa_unanchored_brief_and_wrong_entry_fail_closed():
    from agency.project_qa import check_coverage
    checks = [(["python", "health.py"], "", {"total": 12})]
    for brief in ("Improve billing.", "Run python main.py. Return JSON with keys total."):
        with pytest.raises(OrderError):
            check_coverage(checks, derive(brief, LEDGER))


def test_qa_requires_each_requested_operation():
    from agency.project_qa import check_coverage
    web = derive("Implement GET /items and GET /orders via python request.py URL.", WEB)
    first = (["python", "request.py", "/items"], "", {"items": []})
    second = (["python", "request.py", "/orders"], "", {"orders": []})
    with pytest.raises(OrderError, match="/orders"):
        check_coverage([first], web)
    check_coverage([first, second], web)
    cli = derive("Support --from and --to in python main.py.", LEDGER)
    with pytest.raises(OrderError, match="--to"):
        check_coverage([(["python", "main.py", "--from=3"], "", {"rows": 3})], cli)
    check_coverage([(["python", "main.py", "--from=3", "--to", "5"], "", {"rows": 3})], cli)
    with pytest.raises(OrderError):
        check_coverage([(["python", "main.py"], "", {"ok": True})],
                       derive("Change invoicing in python main.py.", LEDGER))
