import asyncio
import copy
import json

import pytest

from agency.agent_routes import AgentRoutes
from agency.intelligent import IntelligentOrders
from agency.orders import OrderError, digest
from agency.privacy import mask, mask_value

from test_stage4_selective import Provider, order


@pytest.mark.parametrize("context", [
    {"OAuth": {"client_secret": "syntheticAlpha", "RefreshToken": ["syntheticBeta", {"part": "syntheticGamma"}]}},
    r'Example {"PASSWORD":"syntheticAlpha\"syntheticBeta\nsyntheticGamma"} and public notes',
    'client-secret = "syntheticAlpha"\nREFRESH_TOKEN = ["syntheticBeta",\n "syntheticGamma"]',
    'password: |-\n  syntheticAlpha\n  syntheticBeta\napi_key: syntheticGamma',
    'export OAuth.ClientSecret="syntheticAlpha\nsyntheticBeta"\nAuthorization: Bearer syntheticGamma',
    'client_secret=syntheticAlpha\\\n  syntheticBeta\nsecret: "syntheticGamma',
    'Authorization: Digest username="syntheticAlpha", response="syntheticBeta"\n  syntheticGamma',
    'See https://example.test/public?refresh_token=syntheticAlpha&x=1 and '
    'https://syntheticBeta:syntheticGamma@example.test/path',
    'Client Secret="syntheticAlpha" + "syntheticBeta" "syntheticGamma"',
    'password=syntheticAlpha,syntheticBeta&syntheticGamma',
    r'Example {\"private_key\":\"syntheticAlpha,syntheticBeta;syntheticGamma\"}',
    'Here is TOML\n\x60\x60\x60toml\n[oauth]\nclient_secret = ["syntheticAlpha", "syntheticBeta", "syntheticGamma"]\n\x60\x60\x60',
    'password = ["syntheticAlpha"] + ["syntheticBeta"] + "syntheticGamma"',
    '{"secret":"syntheticAlpha","secret":"[скрыто]","item":{"key":"oauth_token","value":"syntheticBeta"},'
    '"headers":[["Authorization","Basic syntheticGamma"]]}',
])
def test_negotiator_redacts_complete_values_without_mutating_context(context):
    original = copy.deepcopy(context)
    model = Provider()
    asyncio.run(AgentRoutes(model).negotiate("Keep public notes https://example.test/public", [
        {"direction": "inbound", "body": context},
    ]))
    prompt = model.calls[0][1]
    assert all(f"synthetic{part}" not in prompt for part in ("Alpha", "Beta", "Gamma"))
    assert "Keep public notes https://example.test/public" in prompt
    assert context == original


def test_structured_context_preserves_public_values_and_redacts_nested_containers():
    raw = r'{"public":{"url":"https://example.test/catalog"},"client\u005fsecret":[1,{"value":"test"}],"flag":true}'
    assert json.loads(mask(raw)) == {"public": {"url": "https://example.test/catalog"},
                                    "client_secret": "[скрыто]", "flag": True}
    assert mask_value({"API key": False, "public_port": 443, "token_count": 15}) == {
        "API key": "[скрыто]", "public_port": 443, "token_count": 15}
    assert mask("A" * 12_000 + " public text") == "A" * 12_000 + " public text"


def test_attachment_swap_and_restore_during_execution_cannot_certify_other_bytes(tmp_path):
    _, orders, directory = order(tmp_path, attachments=["input.txt"])
    original = directory / "input" / "input.txt"
    original.write_text("Approved", encoding="utf-8")
    execution = []
    inspection = []

    class Guest:
        def run(self, code, files):
            original.write_text("Substituted", encoding="utf-8")
            execution.append(files[0].read_text(encoding="utf-8"))
            original.write_text("Approved", encoding="utf-8")
            return {"document": "# Report\n\n" + execution[-1]}

    def verify(brief, files, candidate):
        inspection.append(files[0].read_text(encoding="utf-8"))
        return []

    worker = IntelligentOrders(orders, Provider(), verify, tmp_path / "library", guest=Guest())
    result = asyncio.run(worker.run("order"))
    assert execution == ["Approved"]
    assert inspection == []
    assert result.status == "needs_review"
    assert not (directory / "qa" / "result.json").exists()
    calls = []

    class StableGuest:
        def run(self, code, files):
            calls.append(files[0].read_text(encoding="utf-8"))
            return {"document": "# Report\n\n" + calls[-1]}

    restarted = IntelligentOrders(orders, Provider(), verify, tmp_path / "library", guest=StableGuest())
    result = asyncio.run(restarted.run("order"))
    assert result.status == "qa_passed"
    assert calls == inspection == ["Approved"]
    assert json.loads(result.qa_report.read_text(encoding="utf-8"))["inputs"] == {"input/input.txt": digest(original)}
    assert asyncio.run(restarted.run("order")).status == "qa_passed"
    assert calls == inspection == ["Approved"]


@pytest.mark.parametrize("phase", ["before_execution", "during_qa"])
def test_substituted_source_cannot_enter_execution_or_qa(tmp_path, phase):
    _, orders, directory = order(tmp_path, attachments=["input.txt"])
    original = directory / "input" / "input.txt"
    original.write_text("Approved", encoding="utf-8")
    seen = []

    class Model(Provider):
        async def run(self, route, prompt, schema):
            if phase == "before_execution" and schema["required"][0] == "name":
                original.write_text("Substituted", encoding="utf-8")
            return await super().run(route, prompt, schema)

    class Guest:
        def run(self, code, files):
            seen.append(files[0].read_text(encoding="utf-8"))
            return {"document": "# Report"}

    def verify(brief, files, artifact):
        original.write_text("Substituted", encoding="utf-8")
        seen.append(files[0].read_text(encoding="utf-8"))
        original.write_text("Approved", encoding="utf-8")
        return []

    worker = IntelligentOrders(orders, Model(), verify, tmp_path / "library", guest=Guest())
    assert asyncio.run(worker.run("order")).status == "needs_review"
    assert seen == ([] if phase == "before_execution" else ["Approved", "Approved"])
    assert not (directory / "qa" / "result.json").exists()


def test_deterministic_executor_uses_snapshot_and_rejects_aba(tmp_path, monkeypatch):
    from agency.orders import JOBS

    _, orders, directory = order(tmp_path, kind="sales_summary", source="sales.csv")
    source = directory / "input/sales.csv"
    approved = "category,amount\nA,10\n"
    source.write_text(approved, encoding="utf-8")
    transform, name, extension = JOBS["sales_summary"]
    seen = []

    def change_while_reading(snapshot, output):
        source.write_text("category,amount\nB,200\n", encoding="utf-8")
        seen.append(snapshot.read_text(encoding="utf-8"))
        result = transform(snapshot, output)
        source.write_text(approved, encoding="utf-8")
        return result

    monkeypatch.setitem(JOBS, "sales_summary", (change_while_reading, name, extension))
    assert orders.run("order").status == "needs_review"
    assert seen == [approved]
    assert not (directory / "qa/result.json").exists()


def test_legacy_report_and_dag_cannot_certify_an_artifact(tmp_path):
    store, orders, _ = order(tmp_path)
    counts = []

    class Guest:
        def run(self, code, files):
            counts.append("executed")
            return {"document": "# Report"}

    worker = IntelligentOrders(orders, Provider(), None, tmp_path / "library", guest=Guest())
    assert (first := asyncio.run(worker.run("order"))).status == "qa_passed"
    data = json.loads(first.qa_report.read_text(encoding="utf-8"))
    data["brief_snapshot"] = data.pop("input_snapshot")
    first.qa_report.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(OrderError, match="повторная QA"):
        orders.verified_delivery("order")

    store.write("UPDATE dag_tasks SET workflow='legacy/' || workflow WHERE workflow LIKE 'order/build/%'")
    store.write("UPDATE agent_tasks SET input='{}' WHERE role IN ('Data','QA')")
    worker = IntelligentOrders(orders, Provider(), None, tmp_path / "library", guest=Guest())
    assert asyncio.run(worker.run("order")).status == "qa_passed"
    assert counts == ["executed", "executed"]


def test_qa_of_a_modified_snapshot_is_not_cached(tmp_path):
    _, orders, directory = order(tmp_path, attachments=["input.txt"])
    (directory / "input/input.txt").write_text("Approved", encoding="utf-8")
    inspections = []

    class Guest:
        def run(self, code, files):
            return {"document": "# Report"}

    def verify(brief, files, artifact):
        inspections.append(files[0].read_text(encoding="utf-8"))
        if len(inspections) == 1:
            files[0].write_text("Substituted", encoding="utf-8")
            files[0].write_text("Approved", encoding="utf-8")
        return []

    worker = IntelligentOrders(orders, Provider(), verify, tmp_path / "library", guest=Guest())
    assert asyncio.run(worker.run("order")).status == "needs_review"
    assert asyncio.run(worker.run("order")).status == "qa_passed"
    assert inspections == ["Approved", "Approved"]
