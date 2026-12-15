import asyncio
from datetime import UTC, datetime

import httpx
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Message, Update

from kwork_agent.scheduler import Monitoring
from kwork_agent.telegram import build_dispatcher, notifier
from test_agent import make_agent


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        if isinstance(method, SendMessage):
            return Message.model_validate({
                "message_id": len(self.requests), "date": datetime.now(UTC),
                "chat": {"id": method.chat_id, "type": "private"}, "text": method.text,
            }, context={"bot": bot})
        return True

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""


def update(user_id, text, callback=False):
    user = {"id": user_id, "is_bot": False, "first_name": "Test"}
    message = {"message_id": 200, "date": datetime.now(UTC), "from": user,
               "chat": {"id": user_id, "type": "private"}, "text": text}
    payload = {"message": message}
    if callback:
        payload = {"callback_query": {"id": "cb1", "from": user, "chat_instance": "demo",
                                      "message": message, "data": text}}
    return Update.model_validate({"update_id": 1, **payload})


async def test_monitoring_commands_and_callback_flow(tmp_path):
    session = Session()
    async with (Bot("123456:TestToken", session=session) as bot,
                httpx.AsyncClient() as client):
        agent = make_agent(tmp_path, client, telegram_owner_id=321)
        did_notify = asyncio.Event()
        send = notifier(bot, agent)

        async def wrapped(record):
            result = await send(record)
            did_notify.set()
            return result

        monitoring = Monitoring(agent, wrapped)
        dispatcher = build_dispatcher(agent, monitoring)
        monitoring.configure(immediately=True)
        monitoring.scheduler.start()
        try:
            await asyncio.wait_for(did_notify.wait(), timeout=5)
            key = "900000000000001"
            assert len(session.requests[0].reply_markup.inline_keyboard) == 4
            await dispatcher.feed_update(bot, update(444, "/settings"))
            assert len(session.requests) == 1
            await dispatcher.feed_update(bot, update(321, "/set monitoring off"))
            assert not agent.prefs().monitoring
            assert not monitoring.scheduler.get_job("monitor")
            await dispatcher.feed_update(bot, update(321, f"show:{key}", callback=True))
            assert "Объединю" in session.requests[-1].text
            await dispatcher.feed_update(bot, update(321, f"regen:{key}", callback=True))
            assert "Сопоставлю" in session.requests[-1].text
            await dispatcher.feed_update(bot, update(321, f"/price {key} 6990"))
            assert agent.store.record(key).price == 6990
            await dispatcher.feed_update(bot, update(321, f"details:{key}", callback=True))
            assert "Ручная работа" in session.requests[-1].text
            await dispatcher.feed_update(bot, update(321, f"prepare:{key}", callback=True))
            assert session.requests[-1].reply_markup.inline_keyboard[0][0].copy_text.text
            assert agent.store.record(key).state == "prepared"
            await dispatcher.feed_update(bot, update(321, f"skip:{key}", callback=True))
            assert agent.store.record(key).state == "skipped"
        finally:
            monitoring.scheduler.shutdown()
            await asyncio.sleep(0)


async def test_setup_mode_only_returns_telegram_id(tmp_path):
    session = Session()
    async with (Bot("123456:TestToken", session=session) as bot,
                httpx.AsyncClient() as client):
        agent = make_agent(tmp_path, client)
        monitoring = Monitoring(agent, notifier(bot, agent))
        dispatcher = build_dispatcher(agent, monitoring)
        await dispatcher.feed_update(bot, update(321, "/scan"))
        assert not session.requests
        await dispatcher.feed_update(bot, update(321, "/start"))
        assert "321" in session.requests[0].text
