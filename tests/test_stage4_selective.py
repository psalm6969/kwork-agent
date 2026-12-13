import asyncio
import json
import shutil

import pytest

from agency.agent_routes import AgentRoutes
from agency.codex import CodexResult
from agency.intelligent import IntelligentOrders
from agency.orders import OrderError, OrderExecutor, digest
from agency.store import Store, now


SOURCE = "https://example.test/public"
BRIEF = "Prepare a Markdown report."


class Provider:
    def __init__(self):
        self.calls = []

    async def run(self, route, prompt, schema):
        kind = schema["required"][0]
        self.calls.append((kind, prompt))
        response = {
            "objective": {"objective": "Report", "research_keywords": [], "developer": "Implement",
                          "data": "Read", "qa": "Check"},
            "criteria": {"criteria": ["Report"], "uncertainties": []},
            "requirements_changed": {"requirements_changed": False, "proposed_changes": [],
                                     "confirmed_terms": [], "questions": [], "draft_answer": "Confirmed"},
            "sources": {"sources": [SOURCE], "keywords": ["reports"]},
            "supported_claims": {"supported_claims": [], "discrepancies": [], "freshness_gaps": []},
            "name": {"name": "report", "code": "# fixture", "description": "Markdown"},
            "defects": {"defects": [], "unverified_criteria": []},
        }[kind]
        return CodexResult(response, "test", "low", 0, {})


def test_direct_negotiation_masks_brief_and_chat_before_codex():
    model = Provider()
    asyncio.run(AgentRoutes(model).negotiate(
        'Deliver on Friday. {"api_key": "fixture secret with spaces"} Email owner@example.test',
        [{"direction": "inbound", "body": "Keep Friday. +7 (921) 123-45-67 Authorization: Bearer privateProof"}],
    ))
    _, prompt = model.calls[0]
    for sensitive in ("fixture secret with spaces", "owner@example.test", "921", "privateProof"):
        assert sensitive not in prompt
    assert prompt.count("[скрыто]") == 4
    assert "Deliver on Friday" in prompt and "Keep Friday" in prompt


class Guest:
    def run(self, code, files):
        return {"document": "# Report\n\nComplete."}


def order(tmp_path, **spec):
    store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
    orders = OrderExecutor(tmp_path / "orders", store)
    directory = orders.create("order", BRIEF, {"kind": "intelligent_system", "attachments": [], **spec})
    return store, orders, directory


def inbound(store, body):
    store.write("INSERT INTO messages(order_id,direction,body,created_at) VALUES('order','inbound',?,?)", (body, now()))


def test_new_chat_only_repeats_negotiator_and_restart_reuses_results(tmp_path):
    store, orders, directory = order(tmp_path, negotiate=True, semantic_review=True,
                                     discover_sources=True, compare_sources=True, seeds=[SOURCE])
    research_calls = []

    class Research:
        def __init__(self, scope):
            assert scope == {"example.test"}

        def collect(self, seeds, selectors, folder, *, require_follow):
            assert (seeds, selectors, require_follow) == ([SOURCE], ["reports"], False)
            research_calls.append(seeds)
            folder.mkdir()
            page = folder / "source.html"
            page.write_text("<p>Public evidence</p>", encoding="utf-8")
            manifest = folder / "research.json"
            manifest.write_text(json.dumps({"pages": [{"url": SOURCE, "title": "Public report", "rows": [],
                                                      "html_file": page.name, "sha256": digest(page)}]}), encoding="utf-8")
            return manifest

    inbound(store, "Friday works.")
    model = Provider()
    run = IntelligentOrders(orders, model, None, tmp_path / "library", guest=Guest(), research=Research)
    result = asyncio.run(run.run("order"))
    assert result.status == "qa_passed"
    assert sorted(kind for kind, _ in model.calls) == sorted(
        ["objective", "criteria", "requirements_changed", "sources", "supported_claims", "name", "defects"])
    assert all(BRIEF in prompt for kind, prompt in model.calls if kind in {"name", "defects", "criteria"})

    inbound(store, "Confirm Friday again.")
    reopened = Store(store.path, simulation=True)
    model = Provider()
    restarted = IntelligentOrders(OrderExecutor(orders.root, reopened), model, None, tmp_path / "library",
                                   guest=Guest(), research=Research)
    assert asyncio.run(restarted.run("order")).status == "qa_passed"
    assert [kind for kind, _ in model.calls] == ["requirements_changed"]
    assert research_calls == [[SOURCE]]
    model.calls.clear()
    assert asyncio.run(restarted.run("order")).status == "qa_passed"
    assert model.calls == []
    assert restarted.orders.verified_delivery("order").read_bytes() == result.artifact.read_bytes()
    report = directory / "qa" / "result.json"
    old = json.loads(report.read_text(encoding="utf-8"))
    del old["input_snapshot"]
    report.write_text(json.dumps(old), encoding="utf-8")
    with pytest.raises(OrderError, match="повторная QA"):
        restarted.orders.verified_delivery("order")


@pytest.mark.parametrize("changed", ["task.md", "requirements.json"])
def test_request_changed_at_read_cannot_be_certified(tmp_path, monkeypatch, changed):
    _, orders, directory = order(tmp_path, semantic_review=True)
    target = directory / changed
    copy_file = shutil.copyfileobj

    def read_and_change(source, destination):
        copy_file(source, destination)
        if source.name == str(target):
            target.write_bytes(target.read_bytes() + b" ")

    monkeypatch.setattr(shutil, "copyfileobj", read_and_change)
    model = Provider()
    run = IntelligentOrders(orders, model, None, tmp_path / "library", guest=Guest())
    assert asyncio.run(run.run("order")).status == "needs_review"
    assert not (directory / "qa" / "result.json").exists()
    assert all(kind not in {"name", "defects"} for kind, _ in model.calls)
