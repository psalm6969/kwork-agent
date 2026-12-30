import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import time

from agency.engine import Agency, eligible
from agency.kwork import parse_card, portfolio_requirement
from agency.platform import Project, Proposal, Submission
from agency.store import Store
from agency.telegram import Telegram


def test_explicit_market_metadata_and_unknown_survive_restart(tmp_path):
    project = parse_card("42", "Оформление разделов на сайте wordpress", """Оформление разделов на сайте wordpress
Оформить раздел по примеру.
Цена 500 ₽
Осталось: 21 ч. 23 мин.
Предложений: 7
Стоимость отклика: 1 коннект
""")
    assert project.proposal_count == 7 and project.connect_cost == 1
    assert project.published_at is None and project.listing_time == "21 ч. 23 мин."
    db = tmp_path / "local.db"
    store = Store(db, simulation=True)
    assert eligible(project, store.settings())[0]
    store.observe_project(project, True, "")
    info = Store(db, simulation=True).query("SELECT * FROM scout_catalog WHERE id='42'")[0]
    assert (info["proposal_count"], info["connect_cost"], info["published_at"]) == (7, 1, None)
    assert info["first_seen"]
    unknown = parse_card("43", "Excel", "Excel\nЦена 500 ₽\nОсталось: 1 день")
    assert unknown.proposal_count is None and unknown.connect_cost is None


def test_telegram_approval_and_single_mock_send_with_compact_receipt(tmp_path):
    async def run():
        db = tmp_path / "local.db"
        store = Store(db)
        store.update(mode="semi_auto", cold_start=True, mvp_verified=True, telegram_event_cursor=0,
                     scout_rubrics="all", scan_minutes=15, daily_offers=1)
        project = Project("kwork", "42", "https://kwork.ru/projects/42/view", "Оформление разделов на сайте wordpress",
                          "Оформить один раздел по примеру", 500, 500, "21 ч.", proposal_count=7)
        store.observe_project(project, True, "")
        store.write("UPDATE projects SET status='analyzed' WHERE platform='kwork' AND id='42'")
        body = "Здравствуйте! Начну с одного раздела: оформлю по вашему примеру и проверю отображение. " * 5
        store.offer("kwork", Proposal("42", "Оформление первого раздела", body, 500, 1))
        store.confirm_kwork_connects(1, (date.today()+timedelta(days=30)).isoformat(), source="fixture")

        async def submit(proposal, before_click):
            before_click()
            assert proposal.body == body
            return Submission("sent", "Подтверждено тестовой историей", (1, 0))

        fake = SimpleNamespace(name="kwork", submit=AsyncMock(side_effect=submit))
        agency = Agency(store, [fake], stop_file=tmp_path / "stop.flag")
        bot = Telegram("123456:LOCALTEST", 1, agency, None)
        bot.bot.send_message = AsyncMock()
        message = SimpleNamespace(answer=AsyncMock())
        try:
            assert not await agency.send_one()          # no owner approval
            await bot.run_command(message, "offer_decide", "kwork/42 approve")
            assert await agency.send_one()              # fake adapter only
            assert not await agency.send_one()          # cannot submit twice
            # Confirmed sales receipts must not wait for the general notice interval.
            bot.last_notice = time.monotonic()
            await bot.notifications()
            assert any("✅ Отклик отправлен" in c.args[1] for c in bot.bot.send_message.await_args_list)
            bot.last_notice = None
            await bot.notifications()
            texts = [call.args[1] for call in bot.bot.send_message.await_args_list]
            receipt = next(c for c in bot.bot.send_message.await_args_list if "✅ Отклик отправлен" in c.args[1])
            assert body.strip() not in receipt.args[1] and "500 ₽" in receipt.args[1] and "срок: 1" in receipt.args[1]
            assert "Коннекты: −1" in receipt.args[1] and "остаток по учёту: 0" in receipt.args[1]
            buttons = receipt.kwargs["reply_markup"].inline_keyboard
            assert buttons[0][0].url == project.url and buttons[1][0].callback_data == "ops:sent_text:42"
            await bot.operator_callback(message, "sent_text:42")
            assert message.answer.await_args.args[0] == body
            await bot.run_command(message, "start", "")
            assert message.answer.await_args.kwargs["reply_markup"].is_persistent
            # Owner opens the saved receipt from the persistent "Отклики" menu.
            message.from_user, message.chat, message.text = SimpleNamespace(id=1), SimpleNamespace(type="private"), "📨 Отклики"
            await bot.natural(message)
            assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "ops:sent_offer:42"
            await bot.operator_callback(message, "sent_offer:42")
            assert body not in message.answer.await_args.args[0]
            assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url == project.url
            await bot.notifications()
            assert sum("✅ Отклик отправлен" in c.args[1] for c in bot.bot.send_message.await_args_list) == 1
            assert any("Найден кандидат" in t and project.url in t for t in texts)
            agency.stop()
            assert not await agency.send_one()
        finally:
            await bot.bot.session.close()
        reopened = Store(db)
        restarted = Telegram("123456:LOCALTEST", 1, Agency(reopened,[fake],stop_file=tmp_path/"stop.flag"), None)
        restarted.bot.send_message = AsyncMock()
        try:
            await restarted.notifications()
            assert not any("✅ Отклик отправлен" in c.args[1] for c in restarted.bot.send_message.await_args_list)
        finally:
            await restarted.bot.session.close()
        assert reopened.settings()["scan_minutes"] == 15 and reopened.settings()["scout_rubrics"] == "all"
        assert reopened.kwork_connects_available() == 0
        assert not await Agency(reopened,[fake],stop_file=tmp_path/"stop.flag").send_one()
        fake.submit.assert_awaited_once()
    asyncio.run(run())


def test_portfolio_gate_reports_required_rubric_without_debit_or_retry(tmp_path):
    notice = "Кворки\nЗагрузите работы в портфолио рубрики\nУ вас нет портфолио в рубрике Веб-дизайн и в смежных рубриках."
    assert portfolio_requirement(notice) == "Веб-дизайн"
    assert portfolio_requirement("У вас нет портфолио в рубрике Веб-дизайн и в смежных рубриках.") is None

    async def run():
        store = Store(tmp_path / "local.db")
        store.update(mode="semi_auto", mvp_verified=True, telegram_event_cursor=0)
        project = Project("kwork", "42", "https://kwork.ru/projects/42/view", "Оформление раздела WordPress",
                          "Оформить по примеру", 500, 500)
        store.observe_project(project, True, "")
        store.write("UPDATE projects SET status='analyzed' WHERE id='42'")
        store.offer("kwork", Proposal("42", "Оформление раздела", "Тестовый текст", 500, 1))
        store.decide_offer("kwork", "42", True, lambda: False)
        store.confirm_kwork_connects(1, (date.today()+timedelta(days=30)).isoformat(), source="fixture")
        fake = SimpleNamespace(name="kwork", submit=AsyncMock(return_value=Submission("blocked", "PORTFOLIO_REQUIRED: Веб-дизайн")))
        agency = Agency(store, [fake])
        assert await agency.send_one()
        assert not await agency.send_one()
        assert store.kwork_connects_available() == 1
        assert store.query("SELECT status,attempted_at FROM offers WHERE project_id='42'") == [{"status":"blocked","attempted_at":None}]
        event = store.query("SELECT * FROM events WHERE label='Требуется портфолио Kwork'")[0]
        text = Telegram.notification_text(event)
        assert "Веб-дизайн" in text and project.url in text and "Отклик не отправлен" in text
        fake.submit.assert_awaited_once()
    asyncio.run(run())
