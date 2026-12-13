"""Synthetic acceptance probes against the final provider and real offline WASI."""
import asyncio
import json
import os
from pathlib import Path
import shutil

import pytest

from agency.agent_routes import AgentRoutes
from agency.engine import pilot_text
from agency.intelligent import IntelligentOrders
from agency.orders import OrderError, OrderExecutor
from agency.store import Store
from agency.wasm import PythonGuest, RUNTIME
from test_stage4_selective import Provider, inbound, order


@pytest.mark.parametrize("body", [
    "refresh_token:\nFlagRefresh",
    "Пароль для входа: FlagLogin",
    '[{"Key":"client_secret","Value":"FlagOAuth"}]',
    r'oauth."client_secre\u0074" = "FlagDotted"',
    'password: "FlagHead" +\n   "FlagTail"',
])
def test_negotiation_at_provider(body):
    for value in (body, pilot_text(body)[:700]):
        model = Provider()
        asyncio.run(AgentRoutes(model).negotiate("Public", [{"body": value}]))
        assert "Flag" not in model.calls[0][1]


def test_preview_boundary(tmp_path):
    store, orders, directory = order(tmp_path, negotiate=True, semantic_review=True, attachments=["data.json"])
    body = json.dumps({"key": "client_secret", "value": "FlagBoundary", "more": "x" * 2000})
    inbound(store, body)
    source = directory / "input/data.json"
    source.write_text(body, encoding="utf8")

    class Guest:
        def run(self, code, files):
            assert files[0].read_text(encoding="utf8") == body
            return {"document": "# Report\n" + body}

    model = Provider()
    worker = IntelligentOrders(orders, model, None, tmp_path / "library", guest=Guest())
    assert asyncio.run(worker.run("order")).status == "qa_passed"
    assert len(model.calls) == 5
    assert [kind for kind, prompt in model.calls if "Flag" in prompt] == []
    assert source.read_text(encoding="utf8") == body


@pytest.fixture(scope="module")
def wasi():
    if not (RUNTIME / "dist/python.wasm").exists():
        pytest.skip("Offline WASI required")
    return PythonGuest()


class Script(Provider):
    async def run(self, route, prompt, schema):
        result = await super().run(route, prompt, schema)
        if schema["required"][0] == "name":
            result.data["code"] = "import json;print(json.dumps({'document':'# '+open('/data/input.txt').read()}))"
        return result


@pytest.mark.parametrize("phase", ["normal", "original", "mount", "snapshot", "negative", "qa"])
def test_host_interference(tmp_path, monkeypatch, wasi, phase):
    sections = ["Replaced"] if phase in {"negative", "qa"} else []
    store, orders, directory = order(tmp_path, attachments=["input.txt"], acceptance={"sections": sections})
    source = directory / "input/input.txt"
    source.write_bytes(b"Approved")
    copy, read = shutil.copyfile, Path.read_text

    def swap(path, operation):
        stamp = path.stat()
        original = path.read_bytes()
        path.write_bytes(original.replace(b"Approved", b"Replaced"))
        try:
            return operation()
        finally:
            path.write_bytes(original)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    def replace_at_copy(src, dst, *args, **kwargs):
        if Path(dst).parent.name.startswith("kwork-wasi-input-"):
            if phase in {"snapshot", "original"}:
                return swap(source if phase == "original" else Path(src), lambda: copy(src, dst))
            if phase == "mount":
                copy(src, dst)
                Path(dst).write_bytes(b"Replaced")
                return dst
        return copy(src, dst, *args, **kwargs)

    def replace_at_qa(path, *args, **kwargs):
        if phase == "qa" and path.name.startswith("candidate-v"):
            return swap(path, lambda: read(path, *args, **kwargs))
        return read(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(shutil, "copyfile", replace_at_copy)
        m.setattr(Path, "read_text", replace_at_qa)
        worker = IntelligentOrders(orders, Script(), None, tmp_path / "library", guest=wasi)
        first = asyncio.run(worker.run("order"))
    reopened = OrderExecutor(orders.root, Store(store.path, simulation=True))
    second = asyncio.run(IntelligentOrders(reopened, Script(), None, tmp_path / "library", guest=wasi).run("order"))
    if sections:
        assert first.status == second.status == "needs_review"
        with pytest.raises(OrderError):
            reopened.verified_delivery("order")
    else:
        assert second.status == "qa_passed"
        assert reopened.verified_delivery("order").read_bytes() == b"# Approved"


@pytest.mark.parametrize("body", [
    'Пароль пользователя: FlagUser',
    'Пароль от почты:\r\nFlagMail',
    'Токен доступа: FlagRu',
    'API key = "FlagKey" +\r\n "FlagSecond"',
    '{"Поле":"Пароль для входа","ЗНАЧЕНИЕ":["FlagLogin"]}',
    'key: client_secret\nvalue: FlagPlain',
    r'{"k\u0065Y":"password","VaLuE":{"nested":"FlagInner"}}',
    r'{"kEy":"password","VaLuE":"FlagCut",',
    r'{"kEy":"password","key":"public","value":"FlagDuplicate"}',
    'oauth."private_key" = """FlagA\nFlagB"""',
    'Bearer\nFlagHeader',
])
def test_extra_context_forms(body):
    model = Provider()
    asyncio.run(AgentRoutes(model).negotiate(body, [{"body": body}]))
    assert "Flag" not in model.calls[0][1]


def test_full_prompts_and_exclusion_reasons(tmp_path, caplog):
    attachments = {
        "credentials.txt": b"FlagUnlabelled",
        "headerless.csv": b"password,FlagHidden\\n",
        "broken.json": b'{"KEY":"password","value":"FlagBroken",',
        "blob.xml": b"<password>FlagXML</password>",
        "bad.txt": b"FlagEncoding\xff",
        "csv.csv": b'Key,Value\npassword,"FlagCSV\nFlagNext"\n',
        "values.tsv": b'user\tclient_secret\nperson\tFlagTSV\n',
        "full.json": json.dumps({"Value": "FlagBack", "public": "Visible", "padding": "x" * 2400,
                                 "Key": "client_secret"}).encode(),
        "config.toml": br'auth."refresh_tok\u0065n" = "FlagToml"',
    }
    store, orders, directory = order(tmp_path, kind="intelligent", attachments=list(attachments),
                                     negotiate=True, semantic_review=True)
    (directory / "task.md").write_text("Public. Пароль для входа: FlagBrief", encoding="utf8")
    for name, body in attachments.items():
        (directory / "input" / name).write_bytes(body)
    inbound(store, "password: FlagChat")

    class Sheet:
        def run(self, code, files):
            assert {f.name: f.read_bytes() for f in files} == attachments
            return {"sheets": {"Report": [["KEY", "Value"], ["password", "FlagResult"]]}}

    model = Provider()
    worker = IntelligentOrders(orders, model, None, tmp_path / "library", guest=Sheet())
    result = asyncio.run(worker.run("order"))
    assert result.status == "qa_passed", result.message
    prompts = dict(model.calls)
    assert set(prompts) == {"criteria", "objective", "requirements_changed", "name", "defects"}
    assert all("Flag" not in value and "Public." in value for value in prompts.values())
    for role in ("name", "defects"):
        assert "Visible" in prompts[role]
        assert "invalid file format" in prompts[role] and "unsupported file type" in prompts[role]
    assert "Flag" not in caplog.text and "invalid file format" in caplog.text
    assert all((directory / "input" / name).read_bytes() == body for name, body in attachments.items())


def test_wasi_manifest_and_limits(wasi):
    from agency.materials import Material
    from agency.wasm import MAX_INPUT, GuestError
    body = b"\x00\xff" * (MAX_INPUT // 2)
    doc = Material("blob.bin", body)
    result = wasi.run("""import pathlib, os, json
p = pathlib.Path('/data/blob.bin')
print(json.dumps({'length':len(p.read_bytes()), 'size':p.stat().st_size,
                  'names':os.listdir('/data'), 'tail':list(p.read_bytes()[-2:])}))
""", [doc])
    assert result == {"length": len(body), "size": len(body), "names": [doc.name], "tail": [0, 255]}
    for files in ([doc, Material("x", b"!")], [Material("../host", b"")],
                  [Material("a", b"a"), Material("A", b"b")]):
        with pytest.raises(GuestError):
            wasi.run("print('{}')", files)
    with pytest.raises(GuestError):
        wasi.run("print('{}')\x00bad", [])


def test_immutable_candidate_and_restart_counts(tmp_path, wasi, monkeypatch):
    from agency import intelligent
    from agency.materials import Material, order_lock
    store, orders, directory = order(tmp_path, negotiate=True, semantic_review=True, attachments=["input.txt"])
    source = directory / "input/input.txt"
    source.write_bytes(b"Approved")
    inspect = intelligent.inspect_artifact
    inspected = []

    def interfere(value, checks):
        assert isinstance(value, Material)
        candidate = directory / "output" / value.name
        original = candidate.read_bytes()
        candidate.write_bytes(b"# Replaced")
        try:
            issues, preview = inspect(value, checks)
            inspected.append(preview["text"])
            return issues, preview
        finally:
            candidate.write_bytes(original)

    monkeypatch.setattr(intelligent, "inspect_artifact", interfere)
    for message, expected in (("Ready", 5), ("Confirmed", 1), (None, 0)):
        if message:
            inbound(store, message)
        reopened = OrderExecutor(orders.root, Store(store.path, simulation=True))
        model = Script()
        worker = IntelligentOrders(reopened, model, None, tmp_path / "library", guest=wasi)
        result = asyncio.run(worker.run("order"))
        assert result.status == "qa_passed", result.message
        assert len(model.calls) == expected
        if expected == 1:
            assert model.calls[0][0] == "requirements_changed"
        frozen = reopened.verified_delivery("order")
        assert frozen.read_bytes() == b"# Approved"
    assert inspected == ["# Approved"]
    with order_lock(directory):
        assert asyncio.run(worker.run("order")).status == "needs_review"
        with pytest.raises(OrderError):
            reopened.verified_delivery("order")
    result.artifact.write_bytes(b"# Replaced")
    assert frozen.read_bytes() == b"# Approved"
    with pytest.raises(OrderError):
        reopened.verified_delivery("order")


@pytest.mark.parametrize("damage", ["qa", "execute", "script", "receipt", "candidate", "task"])
def test_incomplete_cache_never_grants_qa(tmp_path, wasi, damage):
    store, orders, directory = order(tmp_path, attachments=["input.txt"])
    (directory / "input/input.txt").write_bytes(b"Approved")
    worker = IntelligentOrders(orders, Script(), None, tmp_path / "library", guest=wasi)
    first = asyncio.run(worker.run("order"))
    assert first.status == "qa_passed"
    if damage == "receipt":
        report = json.loads(first.qa_report.read_bytes())
        report.pop("qa_proof")
        first.qa_report.write_text(json.dumps(report), encoding="utf8")
        with pytest.raises(OrderError):
            orders.verified_delivery("order")
        return
    if damage == "candidate":
        (directory / "output/candidate-v1.md").write_bytes(b"# Replaced")
    elif damage == "task":
        store.write("DELETE FROM agent_tasks WHERE role='Data'")
    elif damage == "script":
        store.write("UPDATE dag_runs SET result=json_set(result,'$.code','changed') WHERE node='script'")
    elif damage == "execute":
        store.write("UPDATE dag_runs SET result=json_remove(result,'$.execution') WHERE node='execute'")
    else:
        store.write("UPDATE dag_runs SET result=json_remove(result,'$.proof') WHERE node='verify'")
    restart = OrderExecutor(orders.root, Store(store.path, simulation=True))
    second = asyncio.run(IntelligentOrders(restart, Script(), None, tmp_path / "library", guest=wasi).run("order"))
    assert second.status == "needs_review"
    with pytest.raises(OrderError):
        restart.verified_delivery("order")


def test_research_and_analyst_prompts():
    from types import SimpleNamespace
    from agency.codex import Codex

    model = Provider()
    routes = AgentRoutes(model)
    url = "https://example.test/report"
    asyncio.run(routes.discover("client_secret: FlagDiscover", [url], ["example.test"]))
    asyncio.run(routes.compare_sources("Public", [{"url": url, "rows": [
        ["User", "Токен"], ["user", "FlagTable"],
    ]}]))
    assert all("Flag" not in prompt for _, prompt in model.calls)
    prompts = []

    async def intercept(task, prompt, schema):
        prompts.append(prompt)

    fake = SimpleNamespace(run=intercept, analysis_rules=lambda: "Rules")
    asyncio.run(Codex.analyze(fake, [{"title": "Public", "description": "Пароль для входа: FlagCard"}]))
    assert "Public" in prompts[0] and "Flag" not in prompts[0]


def test_guest_cannot_send_raw_stderr_for_revision(wasi):
    from agency.wasm import GuestError
    with pytest.raises(GuestError) as error:
        wasi.run("raise ValueError('FlagGuest')", [])
    assert "FlagGuest" not in str(error.value)
