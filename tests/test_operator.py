import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, User

from agency.approvals import Actions
from agency.engine import Agency
from agency.kwork_exchange import allowed_file, reference
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor
from agency.platform import MarketplaceDetails, MarketplaceMessage, MarketplacePreview, MarketplaceRef, PlatformError, Submission
from agency.store import Store
from agency.telegram import Telegram


def test_approval_is_single_use_and_recovery_never_retries(tmp_path):
    store = Store(tmp_path / "sandbox.sqlite3", simulation=True)
    actions = Actions(store)
    action = actions.request("kwork", "message", "34", {"text": "Заметка"})
    assert actions.request("kwork", "message", "34", {"text": "Заметка"}) == action
    with pytest.raises(PermissionError):
        actions.begin(action, lambda: True)
    assert actions.decide(action, True, 45)
    assert not actions.decide(action, True, 45)
    assert actions.get(action)["decided_by"] == 45
    with pytest.raises(PermissionError):
        actions.begin(action, lambda: False)
    actions.begin(action, lambda: True)
    store.recover()
    assert actions.get(action)["state"] == "unknown"
    with pytest.raises(PermissionError):
        actions.begin(action, lambda: True)


class FixtureExchange:
    name = "kwork"

    def __init__(self):
        self.ref = MarketplaceRef("42", "/track?id=42", "Тест", "active")
        self.attempts = []
        self.messages = [MarketplaceMessage("m1", "Уточнение", "inbound")]

    async def list_orders(self):
        return [self.ref]

    async def read_order(self, ref):
        return MarketplaceDetails(ref, "Структурировать список", tuple(self.messages))

    async def inbox_previews(self):
        return [MarketplacePreview("Список", "Превью без идентификатора")]

    async def send_order_message(self, ref, body, before):
        before([entry.key for entry in self.messages])
        self.attempts.append((ref.key, body))
        return Submission("unknown", "Нет квитанции")

    async def deliver_order_file(self, ref, artifact, before):
        before()
        before()
        self.attempts.append((ref.key, artifact.name))
        return Submission("confirmed", "Тестовая квитанция")


def test_bridge_intake_deduplication_stop_gate_and_unknown_outcome(tmp_path):
    async def check():
        store = Store(tmp_path / "test.sqlite3", simulation=True)
        stop = tmp_path / "stop.flag"
        orders = OrderExecutor(tmp_path / "orders", store)
        adapter = FixtureExchange()
        agency = Agency(store, [adapter], stop_file=stop, orders=orders, external_writes=False)
        bridge = MarketOrders(agency)
        stop.touch()
        with pytest.raises(PlatformError, match="недоступна"):
            await bridge.refresh("kwork", "order")
        stop.unlink()
        assert await bridge.refresh("kwork", "order") == 1
        agency.can_release = lambda *_: True
        await bridge.refresh_details("kwork", "order", "42")
        local = await bridge.import_order("kwork", "42", {"kind": "intelligent", "attachments": []})
        assert local == "kwork-42" and orders.uses_intelligence(local)
        assert await bridge.import_order("kwork", "42", {}) == local
        await bridge.refresh_details("kwork", "order", "42")
        assert store.query("SELECT body FROM messages WHERE order_id=?", (local,)) == [{"body": "Уточнение"}]
        assert not store.query("SELECT 1 FROM tasks")
        action = bridge.stage_message("kwork", "order", "42", "Локальный черновик")
        assert bridge.actions.decide(action, True, 12)
        store.update(mode="semi_auto", mvp_verified=True)
        with pytest.raises(PermissionError):
            await bridge.execute_approved(action)
        agency.external_writes = True
        stop.touch()
        with pytest.raises(PermissionError):
            await bridge.execute_approved(action)
        stop.unlink()
        assert (await bridge.execute_approved(action)).state == "unknown"
        assert bridge.actions.get(action)["state"] == "unknown"
        with pytest.raises(PermissionError):
            await bridge.execute_approved(action)
        assert adapter.attempts == [("42", "Локальный черновик")]
        assert not await bridge.reconcile_message(action)
        adapter.messages.append(MarketplaceMessage("new", "Локальный черновик", "outbound"))
        assert await bridge.reconcile_message(action)
        assert bridge.actions.get(action)["state"] == "confirmed"
        assert len(adapter.attempts) == 1
        assert await bridge.refresh_previews("kwork") == 1
        assert not store.query("SELECT * FROM market_records WHERE kind='thread'")
        assert store.query("SELECT title FROM market_previews") == [{"title": "Список"}]

    asyncio.run(check())


def test_delivery_binds_owner_decision_to_qa_and_file(tmp_path):
    async def check():
        store = Store(tmp_path / "test.sqlite3", simulation=True)
        orders = OrderExecutor(tmp_path / "orders", store)
        adapter = FixtureExchange()
        agency = Agency(store, [adapter], orders=orders)
        agency.can_release = lambda *_: True
        bridge = MarketOrders(agency)
        await bridge.refresh("kwork", "order")
        await bridge.refresh_details("kwork", "order", "42")
        key = await bridge.import_order("kwork", "42", {"kind": "sales_summary", "source": "sales.csv"})
        target = orders.workspace(key)
        (target / "input/sales.csv").write_text("category,amount\na,2.00\n", encoding="utf-8")
        result = orders.run(key)
        assert result.status == "qa_passed"
        action = bridge.stage_delivery("kwork", "42")
        assert bridge.actions.decide(action, True, 12)
        store.update(mode="semi_auto", mvp_verified=True)
        report = target / "qa/result.json"
        original = report.read_bytes()
        report.write_bytes(original + b"\n")
        with pytest.raises(PlatformError, match="изменился"):
            await bridge.execute_approved(action)
        assert not adapter.attempts
        report.write_bytes(original)
        assert (await bridge.execute_approved(action)).state == "confirmed"
        assert len(adapter.attempts) == 1

    asyncio.run(check())


def test_telegram_confirmation_owner_gate_and_no_platform_adapter(tmp_path, monkeypatch):
    async def check():
        store = Store(tmp_path / "operator.sqlite3", simulation=True)
        agency = Agency(store, [], external_writes=False)
        telegram = Telegram("123456:local-fixture", 11, agency, None, operator_only=True)
        message = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=11, type="private"),
                          from_user=User(id=11, is_bot=False, first_name="Owner"))
        monkeypatch.setattr(Message, "answer", AsyncMock())
        queue = Actions(store)
        key = queue.request("kwork", "message", "42", {"text": "local draft"})
        await telegram.run_command(message, "action", key)
        assert Message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == f"act:approve:{key}"
        call = SimpleNamespace(message=message, data=f"act:approve:{key}", from_user=SimpleNamespace(id=9), answer=AsyncMock())
        await telegram.callback(call)
        assert queue.get(key)["state"] == "pending"
        call.from_user.id = 11
        await telegram.callback(call)
        assert queue.get(key)["state"] == "approved" and not agency.platforms
        await telegram.run_command(message, "set", "max_ai_concurrency 2")
        assert store.settings()["max_ai_concurrency"] == 2
        await telegram.run_command(message, "resume", "")
        assert "недоступно" in Message.answer.await_args.args[0]
        await telegram.bot.session.close()

    asyncio.run(check())


def test_kwork_addresses_and_file_names_are_scoped():
    assert reference("https://kwork.ru/track?id=17&token=private", "Заголовок", "order").path == "/track?id=17"
    assert reference("https://kwork.ru/inbox/test-user", "Диалог", "thread").key == "test-user"
    for url in ("https://evil.example/track?id=17", "//evil.example/track?id=17", "/track?id=17&id=18", "/track?id=1#fragment"):
        assert reference(url, "Тест", "order") is None
    assert allowed_file("Цены.xlsx")
    assert not any(allowed_file(name) for name in ("../x.csv", "C:x.csv", "x.xlsm", "run.exe", "x.csv.exe"))
