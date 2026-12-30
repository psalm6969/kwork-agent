import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from datetime import date, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from agency import live_acceptance
from agency.codex import CodexResult
from agency.engine import Agency, fingerprint
from agency.kwork import Kwork, free_connects
from agency.live_acceptance import LiveAcceptance, MODE
from agency.orders import OrderExecutor
from agency.platform import Project, Proposal, Submission
from agency.store import Store
from agency.telegram import Telegram


PROJECT = Project("kwork", "98", "https://kwork.ru/projects/98/view", "Очистка Excel",
                  "Убрать дубли в одном листе Excel и сверить число строк.", 500, 900, "2 дня")
BODY = "Сверю строки исходной книги, удалю дубли по согласованному ключу и верну Excel с контрольной сводкой изменений."
DRAFT = {"title": "Очистка книги Excel", "body": BODY, "price": 750, "days": 2}


def operation(root):
    store = Store(root / "test.sqlite3")
    # The commercial gate requires a verified fee. This is test data, not
    # a claim about Kwork's current real-world commission.
    store.update(confirmed_fee_pct=20)
    store.confirm_kwork_connects(2, (date.today() + timedelta(days=30)).isoformat(), source="fixture")
    orders = OrderExecutor(root / "orders", store)
    agency = Agency(store, [], stop_file=root / "stop.flag", orders=orders, external_writes=False)
    agency.stop()
    return store, agency, LiveAcceptance(agency, root, root / "skills")


def test_only_explicit_free_balance_and_debit_allow_the_click(monkeypatch):
    assert free_connects("Доступно коннектов: 12") is None
    assert free_connects("Бесплатных коннектов: 0") == 0
    assert free_connects("3 бесплатных коннекта") == 3
    assert free_connects("Бесплатные коннекты: 3\nДоступно 4 бесплатных коннекта") is None
    adapter = Kwork(permit=lambda name: name in {"submit", "history"})
    page = Mock()
    page.get_by_text.return_value.filter.return_value.count.return_value = 0
    button = Mock()
    gate = Mock()
    monkeypatch.setattr(adapter, "_page", lambda **_: nullcontext(page))
    monkeypatch.setattr(adapter, "_history", Mock(return_value=False))
    monkeypatch.setattr(adapter, "_fill", Mock(return_value=button))
    result = adapter._submit(Proposal("98", DRAFT["title"], BODY, 750, 2), gate)
    assert result.state == "blocked" and "бесплатного" in result.detail
    gate.assert_not_called()
    button.click.assert_not_called()
    adapter.connect_budget = lambda: None
    result = adapter._submit(Proposal("98", DRAFT["title"], BODY, 750, 2), gate)
    assert result.state == "blocked" and "бесплатного" in result.detail
    gate.assert_not_called()
    button.click.assert_not_called()


def test_only_one_persistent_click_and_no_replay_after_restart(tmp_path):
    store, agency, _ = operation(tmp_path)
    agency.resume()
    store.update(mode=MODE, cold_start=True)
    for identity in ("98", "99"):
        project = Project("kwork", identity, PROJECT.url, PROJECT.title, PROJECT.description, 500, 900)
        store.upsert(project)
        agency._save_analysis(project, {fingerprint(project)}, {"score": 96, "draft": DRAFT, "reason": "fixture"})
    with pytest.raises(PermissionError):
        store.before_click("kwork", "98", agency.stopped)
    store.before_click("kwork", "98", agency.stopped, limited=True)
    store.recover()
    assert store.query("SELECT project_id FROM live_offer_slot") == [{"project_id": "98"}]
    assert store.query("SELECT status FROM offers WHERE project_id='98'") == [{"status": "unknown"}]
    store.finish_offer("kwork", "98", "sent", "история тестового транспорта")
    reopened = Store(store.path)
    with pytest.raises(PermissionError, match="лимит"):
        reopened.before_click("kwork", "99", agency.stopped, limited=True)


def test_operator_requires_explicit_live_acknowledgement(tmp_path, monkeypatch):
    _, agency, pilot = operation(tmp_path)
    start = Mock(return_value=True)
    monkeypatch.setattr(pilot, "start", start)

    async def run():
        bot = Telegram("123456:LOCALTEST", 1, agency, agency.orders, operator_only=True, live=pilot)
        message = SimpleNamespace(answer=AsyncMock())
        try:
            await bot.run_command(message, "live", "")
            await bot.live_callback(message, "arm:any")
            await bot.live_callback(message, "prepare")
            start.assert_not_called()
            code, _ = bot.live_challenge
            await bot.live_callback(message, f"arm:{code}")
            await bot.live_callback(message, f"arm:{code}")
            start.assert_called_once()
            assert agency.stopped()
        finally:
            await bot.bot.session.close()

    asyncio.run(run())


def test_pilot_preserves_score_and_sends_once_with_test_transport(tmp_path, monkeypatch):
    store, owner, pilot = operation(tmp_path)
    submitted = []

    class Browser:
        name = "kwork"
        requires_release = True

        def __init__(self, permit, update_connects, **_):
            self.permit, self.update_connects = permit, update_connects

        async def scan(self):
            assert self.permit("scan") and not self.permit("read_order")
            self.update_connects(2)
            return [PROJECT]

        async def list_orders(self):
            return []

        async def inbox_previews(self):
            return []

        async def detail(self, identity):
            assert identity == PROJECT.id
            return PROJECT

        async def submit(self, proposal, before):
            assert self.permit("submit")
            before()
            submitted.append(proposal.project_id)
            assert not pilot.can_send()
            pilot.wake.set()
            return Submission("sent", "synthetic history receipt")

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        async def quota(self):
            return {"quota": {"primary": {"used_percent": 30}}}

        async def analyze(self, payload):
            return CodexResult({"projects": [{"project_id": "kwork/98", "score": 90, "reason": "fixture", "draft": DRAFT}]},
                               "gpt-6-luna", "low", 0.1, {})

        async def run(self, *args):
            return CodexResult({"reviews": [{"key": "kwork/98", "clear": True, "reason": "fixture"}]},
                               "gpt-6-luna", "low", 0.1, {})

    monkeypatch.setattr(live_acceptance, "Kwork", Browser)
    monkeypatch.setattr(live_acceptance, "Codex", Model)
    notice = AsyncMock()

    async def run():
        assert pilot.start(notice)
        await asyncio.wait_for(pilot.task, timeout=10)

    asyncio.run(run())
    assert submitted == ["98"]
    assert store.query("SELECT DISTINCT score FROM project_analysis") == [{"score": 90}]
    assert store.query("SELECT DISTINCT role FROM dag_runs ORDER BY role") == [
        {"role": "Analyst"}]
    assert owner.stopped() and store.settings()["mode"] == "dry_run"
    assert store.query("SELECT 1 FROM events WHERE label='Отправка Kwork подтверждена'")
    assert not any("Отклик #98" in call.args[0] for call in notice.await_args_list)
