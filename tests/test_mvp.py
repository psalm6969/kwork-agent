import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agency.codex import CodexError, CodexLimitError, CodexResult, environment, route
from agency.engine import Agency, eligible, supported_for_auto
from agency.kwork import parse_card
from agency.platform import Project, Proposal, Submission
from agency.store import Store
from agency.telegram import Telegram, owner_only


PROJECT = Project("kwork", "85", "https://kwork.ru/projects/85/view", "Очистка Excel",
                  "Убрать дубли из таблицы Excel и подготовить итоговую таблицу.", 1100, 2500, "10 ч.")
BODY = "Сверю обе Excel-таблицы, отмечу различия по ключу и подготовлю отдельный лист с результатом и контрольными итогами."
DRAFT = Proposal("85", "Сверка двух Excel-таблиц", BODY, 1400, 2)


class Adapter:
    name = "kwork"

    def __init__(self, state="sent"):
        self.calls = 0
        self.state = state

    async def scan(self):
        return [PROJECT]

    async def detail(self, project_id):
        assert project_id == PROJECT.id
        return PROJECT

    async def submit(self, draft, before_click):
        before_click()
        self.calls += 1
        return Submission(self.state, "Synthetic history result")

    async def reconcile(self, project_id):
        return True


class Model:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    async def analyze(self, projects):
        self.calls += 1
        if self.error:
            raise self.error
        return CodexResult({"projects": [{
            "project_id": projects[0]["project_id"], "score": 92, "reason": "Указан результат",
            "actions": [], "draft": {"title": DRAFT.title, "body": DRAFT.body, "price": 1400, "days": 2},
        }]}, "gpt-6-luna", "low", 0.1, {"input_tokens": 10, "output_tokens": 5})


def test_seed_idempotent_and_backup(tmp_path):
    path = tmp_path / "db.sqlite3"
    store = Store(path)
    Store(path)
    assert store.proposal_rows()[0]["project_id"] == "3277258"
    assert store.proposal_rows()[0]["status"] == "sent"
    assert store.query("SELECT count(*) AS n FROM offers")[0]["n"] == 1
    assert store.backup().is_file()


def test_card_filter_and_routing(tmp_path, monkeypatch):
    text = "Сверка Excel\nСравнить две таблицы\nЖелаемый бюджет: до 1 100 ₽\nДопустимый: до 2 500 ₽\nОсталось: 2 ч. 5 мин. Предложений: 4"
    card = parse_card("85", "Сверка Excel", text)
    assert (card.budget_min, card.budget_max, card.listing_time) == (1100, 2500, "2 ч. 5 мин.")
    store = Store(tmp_path / "db")
    assert eligible(card, store.settings())[0]
    assert supported_for_auto("Очистка Excel", "Убрать дубли")
    assert not supported_for_auto("Очистка Excel", "Возврат формул и макросов")
    store.update(deny_topics=["excel"])
    assert not eligible(card, store.settings())[0]
    assert route("simple")[0] == "gpt-6-luna"
    assert route("complex") == ("gpt-6.2-sol", "high")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    assert "OPENAI_API_KEY" not in environment() and "TELEGRAM_BOT_TOKEN" not in environment()


def test_scan_analysis_cache_and_dry_run(tmp_path):
    db = Store(tmp_path / "db")
    db.update(confirmed_fee_pct=20)
    adapter, model = Adapter(), Model()
    agency = Agency(db, [adapter], model)

    async def run():
        assert await agency.scan() == (1, 1)
        assert await agency.scan() == (1, 1)
        agency.schedule_analysis()
        agency.schedule_analysis()
        assert await agency.process_one()
        assert model.calls == 1
        assert db.query("SELECT input_tokens FROM usage")[0]["input_tokens"] == 10
        assert db.query("SELECT status FROM offers WHERE project_id='85'")[0]["status"] == "draft"
        assert not await agency.send_one()
        assert adapter.calls == 0
        assert not agency.activate()
        await agency.scan()
        agency.schedule_analysis()
        assert not await agency.process_one()

    asyncio.run(run())


def test_activation_uncertain_send_recovery_and_stop(tmp_path):
    db = Store(tmp_path / "db")
    adapter = Adapter("unknown")
    agency = Agency(db, [adapter], stop_file=tmp_path / "stop")

    async def run():
        from datetime import date, timedelta

        db.update(mvp_verified=True)
        db.confirm_kwork_connects(1, (date.today() + timedelta(days=30)).isoformat(), source="fixture")
        assert agency.activate()
        db.upsert(PROJECT)
        db.write("UPDATE projects SET status='analyzed' WHERE id='85'")
        db.offer("kwork", DRAFT)
        assert await agency.send_one()
        assert adapter.calls == 1 and not db.settings()["paused"]
        assert db.kwork_connects()["reserved"] == 1
        db.recover()
        assert not await agency.send_one()
        assert await agency.reconcile() == 1
        assert db.kwork_connects_available() == 0
        assert db.query("SELECT status FROM offers WHERE project_id='85'")[0]["status"] == "sent"
        agency.stop()
        assert not await agency.send_one()
        assert not agency.activate()
        assert adapter.calls == 1

    asyncio.run(run())


def test_pre_activation_draft_and_zero_daily_cap(tmp_path):
    db = Store(tmp_path / "db")
    adapter = Adapter()
    agency = Agency(db, [adapter])

    async def run():
        db.upsert(PROJECT)
        db.write("UPDATE projects SET status='analyzed' WHERE id='85'")
        db.offer("kwork", DRAFT)
        db.update(mvp_verified=True)
        agency.activate()
        assert not await agency.send_one()
        db.write("DELETE FROM offers WHERE project_id='85'")
        db.offer("kwork", DRAFT)
        db.update(daily_offers=0)
        assert not await agency.send_one()
        assert adapter.calls == 0

    asyncio.run(run())


def test_limit_retains_jobs_and_does_not_spend_again(tmp_path):
    db = Store(tmp_path / "db")
    model = Model(CodexLimitError("limit"))
    agency = Agency(db, [Adapter()], model)

    async def run():
        await agency.scan()
        agency.schedule_analysis()
        assert await agency.process_one()
        assert db.query("SELECT state FROM tasks")[0]["state"] == "pending"
        assert not await agency.process_one()
        assert model.calls == 1

    asyncio.run(run())


def test_queue_order_and_restart(tmp_path):
    db = Store(tmp_path / "db")
    db.enqueue("analyze", "x", [], 40)
    db.enqueue("repair", "y", {}, 10)
    assert db.take()["kind"] == "repair"
    db.recover()
    assert db.take()["kind"] == "repair"
    assert db.take()["kind"] == "analyze"


def test_telegram_rejects_unauthorized_and_supports_dry_setup(tmp_path):
    db = Store(tmp_path / "db")
    bot = Telegram("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ", 17, Agency(db, []), None)
    assert owner_only(17, 17, "private") and not owner_only(17, 17, "group")
    denied = SimpleNamespace(from_user=SimpleNamespace(id=88), chat=SimpleNamespace(type="private"), answer=AsyncMock())
    allowed = SimpleNamespace(from_user=SimpleNamespace(id=17), chat=SimpleNamespace(type="private"), answer=AsyncMock())

    async def run():
        await bot.dispatch(denied, SimpleNamespace(command="stop", args=""))
        assert not denied.answer.called and not db.settings()["halted"]
        await bot.dispatch(allowed, SimpleNamespace(command="auto", args=""))
        assert "недоступна" in allowed.answer.call_args.args[0]
        await bot.dispatch(allowed, SimpleNamespace(command="set", args="min_budget 1000"))
        assert db.settings()["min_budget"] == 1000
        await bot.dispatch(allowed, SimpleNamespace(command="stop", args=""))
        assert db.settings()["halted"]
        await bot.bot.session.close()

    asyncio.run(run())
