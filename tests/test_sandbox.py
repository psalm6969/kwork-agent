import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agency.engine import Agency, fingerprint
from agency.orders import OrderError, OrderExecutor
from agency.platform import Project, Proposal
from agency.sandbox import SandboxRun, read_status
from agency.sandbox_cases import CASES, BY_ID
from agency.store import Store


OUTCOMES = {"17": "source_unavailable", "18": "needs_review", "22": "expired", "23": "offer_rejected",
            "25": "customer_rejected"}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_bank_goes_through_production_orchestrator(tmp_path, case):
    run = SandboxRun(tmp_path / "isolated", case)
    result = asyncio.run(run.run())
    assert result["stage"] == OUTCOMES.get(case.id, "accepted"), (
        result, run.store.query("SELECT * FROM events"), run.store.query("SELECT * FROM task_results"))
    assert result["ai_runs"] == 0
    assert run.store.query("SELECT count(*) AS n FROM offers WHERE platform='kwork'") == [{"n": 0}]
    assert run.store.query("SELECT count(*) AS n FROM offers WHERE platform='sandbox' AND status='sent'") == [{"n": 1}]
    timeline = read_status(run.root)
    assert timeline["stage"] == result["stage"]
    assert timeline["events"][0] == "published" and timeline["events"][-1] == result["stage"]
    if result["stage"] == "accepted":
        receipts = run.store.query("SELECT * FROM sandbox_deliveries WHERE verdict='accepted'")
        assert len(receipts) == 1
        assert (run.root / "buyer" / receipts[0]["name"]).is_file()
        assert run.store.query("SELECT * FROM agents WHERE name='QA'")
    if case.scenario in {"revision", "qa_failure"}:
        assert result["revision"] == 2
    if case.scenario == "quota":
        assert run.store.query("SELECT 1 FROM events WHERE label='quota_pause'")
    if case.scenario == "restart":
        assert run.store.query("SELECT attempts FROM tasks WHERE kind='order'") == [{"attempts": 2}]


def test_process_can_resume_without_second_offer(tmp_path):
    root = tmp_path / "isolated"
    first = SandboxRun(root, BY_ID["07"])
    progress = asyncio.run(first.run(steps=2))
    assert progress["stage"] == "proposal_received"
    second = SandboxRun(root, BY_ID["07"])
    assert asyncio.run(second.run())["stage"] == "accepted"
    assert len(second.store.query("SELECT * FROM sandbox_receipts")) == 1
    assert len(second.store.query("SELECT * FROM sandbox_deliveries")) == 1


def test_cold_start_is_configurable_and_caps_orders(tmp_path):
    store = Store(tmp_path / "simulation.db", simulation=True)
    store.update(cold_start=True)
    executor = OrderExecutor(tmp_path / "orders", store)
    for key in ("one", "two"):
        executor.create(key, key, {})
    with pytest.raises(OrderError, match="предел"):
        executor.create("three", "three", {})
    store.update(cold_start=False)
    assert executor.create("three", "three", {}).is_dir()


def test_cold_start_rechecks_old_drafts(tmp_path):
    store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
    store.update(mode="sandbox", cold_start=True)
    project = Project("sandbox", "07", "https://sandbox.invalid/projects/07", "SQL", budget_max=1000)
    store.upsert(project)
    store.offer("sandbox", Proposal("07", "Итоги продаж", "Описание отклика", 500, 2))
    agency = Agency(store, [])
    fingerprints = {fingerprint(project)}
    agency._save_analysis(project, fingerprints, {"score": 94, "reason": "Тест"})
    assert store.query("SELECT status FROM offers")[0]["status"] == "needs_review"
    with pytest.raises(PermissionError):
        store.before_click("sandbox", "07", lambda: False)
    draft = dict(title="Итоги продаж", body="Подготовлю SQL-запрос и проверю контрольные суммы.", price=500, days=2)
    agency._save_analysis(project, fingerprints, {"score": 94, "reason": "Тест", "draft": draft})
    store.before_click("sandbox", "07", lambda: False)
    with pytest.raises(PermissionError):
        store.before_click("sandbox", "07", lambda: False)
    store.upsert(Project("sandbox", "08", "https://sandbox.invalid/projects/08", "SQL", budget_max=1000))
    store.offer("sandbox", Proposal("08", "Сверка", "Цена выше бюджета", 1001, 4))
    with pytest.raises(PermissionError):
        store.before_click("sandbox", "08", lambda: False)


def test_backup_validates_and_restores_without_overwriting(tmp_path):
    source = Store(tmp_path / "sandbox.sqlite3", simulation=True)
    source.update(cold_start=True)
    backup = source.backup()
    target = tmp_path / "recovered.sqlite3"
    Store.restore_copy(backup, target)
    assert Store(target, simulation=True).settings()["cold_start"]
    with pytest.raises(FileExistsError):
        Store.restore_copy(backup, source.path)


def test_finance_refs_and_semi_approval_are_local(tmp_path):
    store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
    assert store.record_finance("A1", "income", 50000)
    assert not store.record_finance("A1", "income", 50000)
    assert store.record_finance("A1", "commission", -5000, "paid-015")
    assert not store.record_finance("A1", "commission", -5000, "paid-015")
    assert store.query("SELECT sum(amount_kopecks) AS balance FROM finance") == [{"balance": 45000}]
    store.update(mode="semi_auto")
    store.offer("kwork", Proposal("20", "Тестовый отклик", "Текст", 500, 2))
    assert store.decide_offer("kwork", "20", True, lambda: False)
    with pytest.raises(PermissionError):
        store.before_click("kwork", "20", lambda: False)
    assert store.decide_offer("kwork", "20", False, lambda: False)


def test_test_grant_does_not_enable_real_writes(tmp_path):
    store = Store(tmp_path / "simulation.db", simulation=True)
    store.update(mode="sandbox", mvp_verified=True)
    agency = Agency(store, [])
    assert not agency.can_release("kwork", "submit")
    with pytest.raises(PermissionError):
        store.before_click("kwork", "3277258", lambda: False)


def test_telegram_sandbox_tracks_order_and_rejects_non_owner(tmp_path, monkeypatch):
    from agency import sandbox
    from agency.telegram import Telegram

    monkeypatch.setattr(sandbox, "SANDBOX_ROOT", tmp_path)
    store = Store(tmp_path / "control" / "control.db", simulation=True)

    async def check():
        client = Telegram("123456:mock-token", 7, Agency(store, []), None, sandbox_only=True)
        try:
            message = SimpleNamespace(from_user=SimpleNamespace(id=8), chat=SimpleNamespace(type="private"),
                                      answer=AsyncMock())
            command = SimpleNamespace(command="sandbox", args="run 03")
            await client.dispatch(message, command)
            message.answer.assert_not_awaited()
            message.from_user.id = 7
            await client.dispatch(message, command)
            run_root = next(tmp_path.glob("tg-*"))
            assert read_status(run_root)["stage"] == "accepted"
            assert any("qa_passed" in call.args[0] for call in message.answer.await_args_list)
            await client.dispatch(message, SimpleNamespace(command="scan", args=""))
            assert "только к Sandbox" in message.answer.await_args.args[0]
        finally:
            await client.bot.session.close()

    asyncio.run(check())
