import asyncio
import json
from pathlib import Path

import pytest

from agency.codex import Codex, CodexLimitError, CodexResult
from agency.intelligent import IntelligentOrders
from agency.orders import OrderError, OrderExecutor, digest
from agency.research import Document, PublicResearch, ResearchError
from agency.reusable_tools import workbook_rows
from agency.sandbox import SandboxRun, trial_report
from agency.sandbox_cases import Case
from agency.sandbox_trials import TRIALS
from agency.store import Store
from agency.wasm import GuestError, PythonGuest, RUNTIME


@pytest.fixture(scope="module")
def guest():
    if not (RUNTIME / "dist/python.wasm").is_file():
        pytest.skip("WASI CPython не установлен")
    return PythonGuest()


def test_wasi_permissions_budget_and_input_mount(tmp_path, guest, monkeypatch):
    secret = tmp_path / "outside.txt"
    secret.write_text("host-only sentinel", encoding="utf-8")
    public = tmp_path / "sample.txt"
    public.write_text("allow-listed input", encoding="utf-8")
    monkeypatch.setenv("SANDBOX_TEST_SECRET", "host secret")
    code = f'''import json, os
def can_read(name):
    try:
        with open(name) as f:
            f.read()
        return True
    except OSError:
        return False
try:
    with open('/data/sample.txt', 'w') as f:
        f.write('changed')
    can_write = True
except OSError:
    can_write = False
try:
    import socket
    s = socket.socket()
    can_network = True
except (OSError, ImportError):
    can_network = False
print(json.dumps({{'read_input': can_read('/data/sample.txt'), 'read_host': can_read({secret.as_posix()!r}),
                   'relative_escape': can_read('/data/../outside.txt'), 'env_secret': 'SANDBOX_TEST_SECRET' in os.environ,
                   'write_input': can_write, 'create_socket': can_network}}))
'''
    assert guest.run(code, [public]) == {"read_input": True, "read_host": False, "relative_escape": False,
                                         "env_secret": False, "write_input": False, "create_socket": False}
    assert public.read_text(encoding="utf-8") == "allow-listed input"
    with pytest.raises(GuestError, match="fuel"):
        guest.run("while True: pass", [])
    with pytest.raises(GuestError, match="лимит размера"):
        guest.run("print('x' * 600000)", [])


def test_public_links_keep_context_across_nested_tables():
    page = Document()
    page.feed('<table><tr><td><table><tr><td>Nested label</td></tr></table></td>'
              '<td><a href="/history.html">History</a></td></tr></table>')
    assert page.links == [("/history.html", "History", ["Nested label", "History"])]
    with pytest.raises(ResearchError):
        PublicResearch({"publisher.example"}).fetch("https://127.0.0.1/private")


class UnitOnlyProvider:
    """Exercises the protocol on a fourth, tiny unit-test job, not on a trial brief."""
    def __init__(self):
        self.calls = []

    async def run(self, route, prompt, schema):
        self.calls.append((route, prompt))
        if route == "simple":
            result = {"objective": "Test workbook", "developer": "Implement a factor", "data": "Read the sample",
                      "qa": "Check via independent arithmetic", "research_keywords": []}
        else:
            factor = 2 if "Wrong factor" in prompt else 3
            result = {"name": "unit factor", "description": "Tiny unrelated QA fixture", "code":
                f"import json\nwith open('/data/number.txt') as f:\n n=int(f.read())\n"
                f"print(json.dumps({{'sheets':{{'Numbers':[['value'],[n*{factor}]]}}}}))"}
        return CodexResult(result, "test-double", "fixture", 0, {})


def test_intelligent_qa_assigns_revision_and_reuses_checked_tool(tmp_path, guest):
    async def check():
        store = Store(tmp_path / "test.sqlite3", simulation=True)
        orders = OrderExecutor(tmp_path / "orders", store)
        model = UnitOnlyProvider()

        def verify(brief, inputs, artifact):
            assert brief.startswith("Produce")
            expected = int(inputs[0].read_text(encoding="utf-8")) * 2
            return [] if list(workbook_rows(artifact)) == [("value",), (expected,)] else ["Wrong factor"]

        executor = IntelligentOrders(orders, model, verify, tmp_path / "library", guest=guest)
        for order, value in (("alpha", "4"), ("beta", "6")):
            home = orders.create(order, "Produce Excel from the attached number.",
                                 {"kind": "intelligent", "attachments": ["number.txt"], "seeds": []})
            (home / "input/number.txt").write_text(value, encoding="utf-8")
            result = await executor.run(order)
            assert result.status == "qa_passed"
            assert list(workbook_rows(result.artifact))[-1] == (int(value)*2,)
            assert digest(orders.prepare_delivery(order, approved=True)) == digest(result.artifact)
        assert [variant for variant, _ in model.calls] == ["simple", "execution", "execution", "simple"]
        assert "Wrong factor" not in model.calls[1][1] and "Wrong factor" in model.calls[2][1]
        assert [row["role"] for row in executor.audit("alpha")] == ["Project Manager", "Developer", "Data", "QA",
                                                                  "Developer", "Data", "QA"]
        assert store.query("SELECT count(*) AS n FROM tool_registry")[0]["n"] == 1
        (home / "input/number.txt").write_text("19", encoding="utf-8")
        with pytest.raises(OrderError, match="изменились"):
            orders.prepare_delivery("beta", approved=True)
        assert (await executor.run("beta")).status == "needs_review"

    asyncio.run(check())


def test_marketplace_delivers_repaired_xlsx_through_shared_agency(tmp_path, guest, monkeypatch):
    from agency import sandbox_trials, sandbox_verification

    case = Case("98", "Excel", "Unit fixture", "intelligent", "Produce Excel from the attached number.", "intelligent")
    monkeypatch.setitem(sandbox_trials.TRIALS, "98", case)
    monkeypatch.setitem(sandbox_trials.ATTACHMENTS, "98", {"number.txt": "5"})

    def verify(case_id, brief, inputs, artifact):
        assert case_id == "98" and brief == case.brief
        expected = int(inputs[0].read_text(encoding="utf-8")) * 2
        return [] if list(workbook_rows(artifact))[-1] == (expected,) else ["Wrong factor"]

    monkeypatch.setattr(sandbox_verification, "verify", verify)
    root = tmp_path / "market-unit"
    run = SandboxRun(root, case, ai=True, model=UnitOnlyProvider(), guest=guest)
    assert asyncio.run(run.run())["stage"] == "accepted"
    assert len(run.store.query("SELECT 1 FROM sandbox_receipts")) == 1
    assert run.store.query("SELECT status FROM orders") == [{"status": "accepted"}]
    evidence = trial_report(root)
    assert evidence["scripts"] == ["tool-v1.py", "tool-v2.py"]
    assert evidence["deliveries"][0]["verdict"] == "accepted"
    assert json.loads(next(role["defects"] for role in evidence["roles"] if role["role"] == "QA")) == ["Wrong factor"]


@pytest.mark.parametrize("number", ["26", "27", "28"])
def test_trial_stages_resume_from_quota_guard_without_model(tmp_path, number):
    class AtReserve:
        async def run(self, *args):
            raise CodexLimitError("Тест порога резерва", launched=False)

    root = tmp_path / f"trial-{number}"
    run = SandboxRun(root, TRIALS[number], ai=True, model=AtReserve())
    assert asyncio.run(run.run(wait_quota=False))["stage"] == "waiting_quota"
    evidence = trial_report(root)
    assert evidence["roles"][0]["role"] == "Project Manager"
    assert evidence["roles"][0]["state"] == "waiting_quota"
    assert evidence["ai_usage"] == evidence["deliveries"] == []
    assert json.loads(run.store.query("SELECT payload FROM tasks WHERE kind='order'")[0]["payload"]) == {"order_id": number}


def test_full_quota_option_respects_official_limits(tmp_path):
    class Provider(Codex):
        async def check_login(self):
            return True

        async def quota(self):
            return {"subscription_only": True, "quota": {"primary": {"used_percent": self.used, "resets_at": None}}, "limit_reached": self.blocked}

        async def _invoke(self, args, **kwargs):
            result = Path(args[args.index("--output-last-message") + 1])
            result.write_text('{"ok":true}', encoding="utf-8")
            return 0, b"", b""

    async def check():
        provider = Provider(tmp_path)
        provider.used, provider.blocked = 72, False
        assert (await provider.run("simple", "test", {})).data == {"ok": True}
        provider.use_full_quota = True
        assert (await provider.run("simple", "test", {})).data == {"ok": True}
        provider.blocked = True
        with pytest.raises(CodexLimitError, match="Официальный"):
            await provider.run("simple", "test", {})
        provider.used, provider.blocked = 100, False
        with pytest.raises(CodexLimitError, match="Официальный"):
            await provider.run("simple", "test", {})

    asyncio.run(check())


def test_override_releases_only_local_sandbox_pause(tmp_path):
    class Model:
        async def run(self, *args):
            raise CodexLimitError("Достигнут внутренний резерв подписки", launched=False)

        async def quota(self):
            return {"limit_reached": False, "quota": {"primary": {"used_percent": 0}}}

    async def check():
        root, case = tmp_path / "saved", TRIALS["28"]
        base = SandboxRun(root, case, ai=True, model=Model())
        await base.run(wait_quota=False)
        resumed = SandboxRun(root, case, ai=True, model=Model(), use_full_quota=True)
        resumed.store.write("UPDATE agent_tasks SET error='Официальный лимит Codex исчерпан'")
        assert (await resumed.run(steps=0))["stage"] == "waiting_quota"
        resumed.store.write("UPDATE agent_tasks SET error='Достигнут внутренний резерв подписки'")
        assert (await resumed.run(steps=0))["stage"] == "queued"
        assert resumed.store.settings()["daily_ai"] == 1
        assert resumed.agency.ignore_daily_ai

    asyncio.run(check())


@pytest.mark.parametrize("kind,author,checks,suffix", [
    ("intelligent_bi", "BI", {"sheets": {"Metrics": {"header": ["Revenue"], "totals": {"Revenue": 8}}}}, ".xlsx"),
    ("intelligent_system", "System Analyst", {"sections": ["Interface", "Acceptance"]}, ".md"),
])
def test_specialist_execution_with_generic_qa(tmp_path, guest, kind, author, checks, suffix):
    class Provider(UnitOnlyProvider):
        async def run(self, route, prompt, schema):
            if route == "simple":
                return await super().run(route, prompt, schema)
            assert f"Ты специалист {author}." in prompt
            value = {"sheets": {"Metrics": [["Revenue"], [8]]}} if suffix == ".xlsx" else {
                "document": "# Interface\nLocal service\n## Acceptance\nSuccessful retrieval"
            }
            code = f"import json\nprint(json.dumps({value!r}))"
            return CodexResult({"name": "fixture", "code": code, "description": "offline contract test"}, "test-double", "fixture", 0, {})

    async def check():
        store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
        orders = OrderExecutor(tmp_path / "orders", store)
        order = orders.create("generic", "Prepare the requested artifact", {"kind": kind, "attachments": [], "acceptance": checks})
        executor = IntelligentOrders(orders, Provider(), None, tmp_path / "library", guest=guest)
        result = await executor.run("generic")
        assert result.status == "qa_passed"
        assert result.artifact.suffix == suffix
        assert json.loads((order / "qa/verdict-v1.json").read_text(encoding="utf-8")) == {"passed": True, "defects": []}
        assert any(row["role"] == author for row in executor.audit("generic"))

    asyncio.run(check())


def test_non_sandbox_intelligence_requires_local_dry_run(tmp_path):
    store = Store(tmp_path / "local.sqlite3")
    orders = OrderExecutor(tmp_path / "orders", store)
    with pytest.raises(OrderError, match="DRY RUN"):
        IntelligentOrders(orders, UnitOnlyProvider(), None, tmp_path / "library")
    executor = IntelligentOrders(orders, UnitOnlyProvider(), None, tmp_path / "library", local_dry_run=True)
    store.update(mode="full_auto")
    with pytest.raises(OrderError, match="DRY RUN"):
        asyncio.run(executor.run("not-started"))
