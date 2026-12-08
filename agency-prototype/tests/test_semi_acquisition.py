import asyncio
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from agency.acquisition import Acquisition, Reader, cards
from agency.codex import Codex, route
from agency.dag import Node, RolePaused, RuntimeJournal, TaskDAG
from agency.engine import Agency
from agency.operator_panels import GROUPS, agent_info, home
from agency.platform import PlatformError, Project
from agency.store import Store


def project(key, title, description, budget):
    return Project("sandbox", key, f"https://example.test/project/{key}", title, description, budget, budget)


def test_acquisition_isolated_ranking_reuse_and_stop(tmp_path):
    local = Store(tmp_path / "acquisition.db", simulation=True)
    working = Store(tmp_path / "working.db")
    baseline = working.settings()
    existing = working.query("SELECT platform,id FROM projects ORDER BY platform,id")
    large = project("large", "CSV продаж: сводка", "Посчитать итог", 3900)
    previous = project("previous", "Excel: удалить дубли", "Одна таблица", 500)
    vague = project("vague", "Excel: аналитика", "", 700)
    sample = project("sample", "Excel: удалить дубли", "Проверить 200 строк", 850)
    scan = AsyncMock(return_value=[large, previous, vague, sample])
    detail = AsyncMock(side_effect=lambda key: {vague.id: vague, sample.id: sample, large.id: large}[key])
    stop = tmp_path / "stop.flag"
    acquisition = Acquisition(local, Reader(scan, detail), master_stop=stop, cold_settings=baseline,
                              excluded={(previous.platform, previous.id)})

    assert asyncio.run(acquisition.collect()) == 3
    rows = cards(local)
    assert [row["id"] for row in rows] == ["sample", "large", "vague"]
    assert rows[0]["score"] == 95 and rows[0]["days"] == 2
    assert sample.title in rows[0]["draft"]
    assert rows[1]["score"] == 95 and rows[1]["draft"] and not rows[2]["draft"]
    assert asyncio.run(acquisition.collect()) == 0
    assert detail.await_count == 3
    assert working.settings() == baseline
    assert working.query("SELECT platform,id FROM projects ORDER BY platform,id") == existing
    stop.touch()
    with pytest.raises(PermissionError):
        asyncio.run(acquisition.collect())
    assert scan.await_count == 2


def test_acquisition_aborts_reads_after_access_error(tmp_path):
    campaign = Store(tmp_path / "campaign.db", simulation=True)
    samples = [project(name, "Excel: убрать дубли", "Один файл", 900) for name in ("1", "2")]
    detail = AsyncMock(side_effect=PlatformError("Доступ ограничен"))
    reader = Reader(AsyncMock(return_value=samples), detail)
    with pytest.raises(PlatformError, match="Доступ ограничен"):
        asyncio.run(Acquisition(campaign, reader, master_stop=tmp_path / "stop.flag").collect())
    detail.assert_awaited_once_with("1")
    assert cards(campaign) == []


def test_durable_stop_queue_and_individual_task_priority(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path, simulation=True)
    store.enqueue("order", "a", {}, 10)
    store.enqueue("order", "b", {}, 10)
    store.enqueue("analyze", "c", [], 40)
    tasks = {row["task_key"]: row["id"] for row in store.query("SELECT * FROM tasks")}
    a, b, c = (tasks[key] for key in ("a", "b", "c"))
    assert store.control_task(b, "raise")
    assert store.control_task(c, "hold")
    store.control("queue", "order", True)
    assert store.take() is None
    store.control("queue", "order", False)
    assert store.take()["id"] == b
    assert not store.control_task(b, "hold")
    marker = tmp_path / "stop.flag"
    Agency(store, [], stop_file=marker, external_writes=False).stop()

    restarted = Store(path, simulation=True)
    worker = Agency(restarted, [], stop_file=marker, external_writes=False)
    assert worker.stopped() and restarted.settings()["halted"]
    assert not asyncio.run(worker.process_one())
    restarted.recover()
    assert restarted.take()["id"] == b
    assert restarted.control_task(c, "resume")
    assert restarted.take()["id"] == a
    assert restarted.take()["id"] == c


def test_paused_role_preserves_completed_independent_branch(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path, simulation=True)
    dag = TaskDAG(RuntimeJournal(store))
    developer, research = AsyncMock(return_value={"code": True}), AsyncMock(return_value={"sources": True})
    qa = AsyncMock(return_value={"pass": True})
    nodes = (Node("develop", "Developer", developer), Node("research", "Research", research),
             Node("review", "QA", qa, ("develop", "research")))
    store.control("role", "Developer", True)
    with pytest.raises(RolePaused):
        asyncio.run(dag.execute("isolated", nodes))
    research.assert_awaited_once()
    developer.assert_not_called()
    qa.assert_not_called()

    store = Store(path, simulation=True)
    assert store.control_paused("role", "Developer")
    store.control("role", "Developer", False)
    assert asyncio.run(TaskDAG(RuntimeJournal(store)).execute("isolated", nodes))["review"] == {"pass": True}
    research.assert_awaited_once()
    developer.assert_awaited_once()
    qa.assert_awaited_once()
    role = agent_info(store, "Research")
    assert "isolated / research" in role and "0 запусков" in role
    assert {button.callback_data for row in home().inline_keyboard for button in row} == {f"hub:{key}" for key in GROUPS}


def test_model_effort_and_login_cache(monkeypatch):
    assert route("simple") == ("gpt-6-luna", "low")
    assert route("analysis") == ("gpt-6.2-sol", "low")
    assert route("execution") == ("gpt-6.2-sol", "medium")
    assert route("complex") == ("gpt-6.2-sol", "high")
    client = Codex(Path("."))
    invoke = AsyncMock(return_value=(0, b"Logged in using ChatGPT", b""))
    monkeypatch.setattr(client, "_invoke", invoke)

    async def check():
        await asyncio.gather(client.check_login(), client.check_login())
        await client.check_login()

    asyncio.run(check())
    invoke.assert_awaited_once()


def test_recovery_in_fresh_process(tmp_path):
    script = """
import json, os, sys
from pathlib import Path
from agency.approvals import Actions
from agency.engine import Agency
from agency.store import Store
root = Path(sys.argv[1])
store = Store(root / "reboot.sqlite3", simulation=True)
engine = Agency(store, [], stop_file=root / "stop.flag", external_writes=False)
actions = Actions(store)
if sys.argv[2] == "before":
    store.enqueue("order", "synthetic", {"order_id": "synthetic"}, 10)
    store.take()
    action = actions.request("sandbox", "message", "dummy", {"text": "synthetic"})
    actions.decide(action, True, 1)
    actions.begin(action, lambda: True)
    engine.stop()
else:
    assert engine.stopped()
    assert store.settings()["halted"] and store.settings()["mode"] == "dry_run"
    store.recover()
row = actions.recent()[0]
print(json.dumps({"pid": os.getpid(), "stop": engine.stopped(), "action": row["state"],
                  "task": store.query("SELECT state FROM tasks")[0]["state"]}))
"""
    evidence = [
        json.loads(subprocess.check_output([sys.executable, "-B", "-c", script, str(tmp_path), phase], timeout=15))
        for phase in ("before", "after")
    ]
    before, after = evidence
    assert before["pid"] != after["pid"]
    assert before["stop"] and after["stop"]
    assert (before["action"], before["task"]) == ("executing", "running")
    assert (after["action"], after["task"]) == ("unknown", "pending")
    print(json.dumps(evidence))


def test_telegram_required_commands_are_safe_in_standalone_panel(tmp_path):
    from agency.orders import OrderExecutor
    from agency.telegram import Telegram

    store = Store(tmp_path / "operator.sqlite3", simulation=True)
    RuntimeJournal(store)
    orders = OrderExecutor(tmp_path / "orders", store)
    marker = tmp_path / "stop.flag"
    agency = Agency(store, [], stop_file=marker, orders=orders, external_writes=False, allow_full_auto=False)
    panel = Telegram("123456:TESTTOKEN12345678", 1, agency, orders, operator_only=True)
    commands = ("start", "dashboard", "projects", "offers", "orders", "messages", "agents", "finance",
                "usage", "settings", "report", "logs", "auto", "manual", "pause", "stop", "resume", "help")

    async def check():
        try:
            for command in commands:
                message = AsyncMock()
                await panel.run_command(message, command, "")
                message.answer.assert_awaited_once()
                if command in {"auto", "resume"}:
                    assert "недоступно" in message.answer.await_args.args[0]
            await panel.operator_callback(AsyncMock(), "role_off:QA")
            assert store.control_paused("role", "QA")
            await panel.operator_callback(AsyncMock(), "role_on:QA")
            assert not store.control_paused("role", "QA")
            assert marker.exists()
            assert store.settings()["halted"] and not agency.activate()
        finally:
            await panel.bot.session.close()

    asyncio.run(check())
