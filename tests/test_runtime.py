import asyncio
from graphlib import CycleError

import pytest

from agency.agent_routes import AgentRoutes
from agency.codex import Codex
from agency.dag import Node, RuntimeJournal, TaskDAG
from agency.engine import Agency
from agency.intelligent import create_workbook
from agency.orders import OrderExecutor
from agency.quality import inspect_artifact
from agency.research import Document
from agency.store import Store


def test_dag_runs_ready_nodes_together_and_restores_completed_outputs(tmp_path):
    async def check():
        store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
        graph = TaskDAG(RuntimeJournal(store))
        first, second = asyncio.Event(), asyncio.Event()

        async def one(_):
            first.set()
            await asyncio.wait_for(second.wait(), 2)
            return {"value": 4}

        async def two(_):
            second.set()
            await asyncio.wait_for(first.wait(), 2)
            return {"value": 7}

        async def join(inputs):
            return inputs["one"]["value"] + inputs["two"]["value"]

        nodes = [Node("one", "BI", one), Node("two", "Research", two), Node("join", "QA", join, ("one", "two"))]
        assert (await graph.execute("order/1", nodes))["join"] == 11
        assert (await graph.execute("order/1", nodes))["join"] == 11
        runs = {row["node"]: row for row in store.query("SELECT * FROM dag_runs")}
        assert len(runs) == 3
        assert max(runs[key]["started_at"] for key in ("one", "two")) < min(runs[key]["ended_at"] for key in ("one", "two"))
        assert runs["join"]["started_at"] >= max(runs[key]["ended_at"] for key in ("one", "two"))
        with pytest.raises(CycleError):
            await graph.execute("bad", [Node("a", "QA", one, ("b",)), Node("b", "Data", two, ("a",))])

    asyncio.run(check())


def test_dag_failure_blocks_dependents_and_finishes_independent_branch(tmp_path):
    async def check():
        store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
        graph = TaskDAG(RuntimeJournal(store))

        async def fail(_):
            raise RuntimeError("Planned failure")

        async def done(_):
            return True

        with pytest.raises(RuntimeError, match="Planned"):
            await graph.execute("test", [Node("bad", "QA", fail), Node("blocked", "BI", done, ("bad",)),
                                         Node("independent", "Research", done)])
        assert {row["node"]: row["state"] for row in store.query("SELECT * FROM dag_tasks")} == {
            "bad": "failed", "blocked": "blocked", "independent": "done"}

    asyncio.run(check())


def test_agency_dispatches_two_orders_without_holding_platform_lock(tmp_path):
    async def check():
        store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
        orders = OrderExecutor(tmp_path / "orders", store)
        reached = {key: asyncio.Event() for key in ("a", "b")}

        class Executor:
            async def run(self, key):
                reached[key].set()
                await asyncio.wait_for(reached["b" if key == "a" else "a"].wait(), 2)
                return orders.result(key, "qa_passed", None, None, "verified")

        agency = Agency(store, [], orders=orders, intelligent=Executor())
        for key in reached:
            orders.create(key, "Test", {"kind": "intelligent"})
            assert agency.enqueue_order(key)
        assert await agency.process_batch()
        assert store.query("SELECT state FROM tasks ORDER BY id") == [{"state": "done"}] * 2

    asyncio.run(check())


def test_shared_slots_and_legacy_daily_setting(tmp_path, monkeypatch):
    monkeypatch.setattr("agency.codex.CODEX_SLOTS", tmp_path / "slots")
    async def check():
        journal = RuntimeJournal(Store(tmp_path / "sandbox.sqlite3", simulation=True))
        keys = {journal.codex_context("m", "low", "sample", {}, daily=1) for _ in range(2)}
        assert len(keys) == 2
        assert {row["id"] for row in journal.store.query("SELECT id FROM codex_runs")} == keys
        active = peak = 0

        class FakeCodex(Codex):
            async def _run(self, *args, **kwargs):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.08)
                active -= 1

        clients = [FakeCodex(tmp_path, concurrency=2, slot_dir=tmp_path / "slots") for _ in range(2)]
        await asyncio.gather(*(clients[index % 2].run("simple", "sample", {}) for index in range(6)))
        assert peak == 2

    asyncio.run(check())


def test_qa_contract_works_without_sandbox_oracle(tmp_path):
    book = tmp_path / "report.xlsx"
    contract = {"sheets": {"Sales": {"header": ["SKU", "Amount"], "unique": ["SKU"], "min_rows": 2,
                                     "totals": {"Amount": "6"}}}}
    create_workbook({"sheets": {"Sales": [["SKU", "Amount"], ["A", 2], ["B", 4]]}}, book)
    assert inspect_artifact(book, contract)[0] == []
    create_workbook({"sheets": {"Sales": [["SKU", "Amount"], ["A", 2], ["A", 1]]}}, book)
    assert len(inspect_artifact(book, contract)[0]) == 2
    doc = tmp_path / "spec.md"
    doc.write_text("# API\n## Acceptance\nTest cases", encoding="utf-8")
    assert inspect_artifact(doc, {"sections": ["API", "Acceptance"]})[0] == []
    assert inspect_artifact(doc, {"sections": ["Data model"]})[0]


def test_negotiator_draft_acknowledges_a_change_without_accepting_it():
    from agency.codex import CodexResult

    class Provider:
        async def run(self, *args):
            return CodexResult({"requirements_changed": True, "confirmed_terms": ["Two days"],
                                "proposed_changes": ["New sheet"], "questions": ["Which period?"],
                                "draft_answer": "New requirements accepted"}, "test", "low", 0, {})

    result = asyncio.run(AgentRoutes(Provider()).negotiate("Existing brief", [{"direction": "inbound", "body": "New sheet"}]))
    assert result["requirements_changed"] and result["confirmed_terms"] == ["Two days"]
    assert result["draft_answer"] == "Получил уточнение. Сверю обновлённый объём и условия.\nWhich period?"


def test_research_extracts_source_dates_and_rejects_unsaved_citations():
    from agency.codex import CodexResult

    source = Document()
    source.feed('<meta property="article:modified_time" content="2026-12-01"><time datetime="2026-11-30"></time>')
    assert [item["value"] for item in source.dates] == ["2026-12-01", "2026-11-30"]

    class Provider:
        async def run(self, *args):
            return CodexResult({"supported_claims": [{"claim": "1", "url": "https://other.example/"}],
                                "discrepancies": [], "freshness_gaps": []}, "test", "low", 0, {})

    with pytest.raises(ValueError, match="несохранённый источник"):
        asyncio.run(AgentRoutes(Provider()).compare_sources("Compare", [{"url": "https://official.example/", "source_dates": source.dates}]))
