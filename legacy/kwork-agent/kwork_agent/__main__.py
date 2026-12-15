import argparse
import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError
from pydantic import ValidationError

from .config import Config, read_profile
from .llm import LLM
from .models import Order
from .scheduler import Monitoring
from .service import Agent
from .store import Store
from .telegram import build_dispatcher, card, notifier


async def run(args):
    if args.command == "demo":
        config = Config(_env_file=None, source="demo", llm_mode="demo", db_path=Path("data/demo.sqlite3"))
    else:
        config = Config()
    read_profile(config.profile_path)
    store = Store(config.db_path)
    if args.command == "import":
        if config.source == "demo":
            raise ValueError("Для импорта задайте SOURCE=manual или SOURCE=imap")
        raw = json.loads(Path(args.path).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw):
            raise ValueError("Импортируемый JSON должен содержать массив проектов")
        now = datetime.now(UTC)
        orders = [Order.model_validate({**item, "received_at": now, "demo": False}) for item in raw]
        print(f"Новых проектов: {store.ingest(orders)}")
        return
    async with httpx.AsyncClient(timeout=httpx.Timeout(40, connect=10), follow_redirects=False) as client:
        agent = Agent(config, store, LLM(config, store, client))
        if args.command in {"demo", "scan"}:
            records = await agent.run(force=True)
            for record in records:
                print(card(record, ZoneInfo(config.timezone)), end="\n\n")
            print(f"Готовых карточек: {len(records)}")
            return

        token = config.telegram_token.get_secret_value()
        if not token:
            raise ValueError("Добавьте TELEGRAM_TOKEN в .env или запустите python -m kwork_agent demo")
        async with Bot(token=token, session=AiohttpSession(timeout=30)) as bot:
            watch = Monitoring(agent, notifier(bot, agent))
            dispatcher = build_dispatcher(agent, watch)
            if config.telegram_owner_id:
                store.recover_interrupted_notices()
                watch.configure(immediately=True)
                watch.scheduler.start()
            try:
                await dispatcher.start_polling(bot, close_bot_session=False, handle_signals=True,
                                               allowed_updates=["message", "callback_query"])
            finally:
                if watch.scheduler.running:
                    watch.scheduler.shutdown()
                    await asyncio.sleep(0)


def main():
    parser = argparse.ArgumentParser(description="Kwork assistant")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("demo", help="Офлайн-демо")
    commands.add_parser("scan", help="Проверка и печать карточек без Telegram")
    import_parser = commands.add_parser("import", help="Импорт списка проектов из JSON")
    import_parser.add_argument("path")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # HTTP clients can include request URLs in logs. Keep provider URLs out of normal logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    try:
        asyncio.run(run(args))
    except ValidationError as error:
        parser.exit(2, "\n".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                                for item in error.errors(include_input=False, include_context=False)) + "\n")
    except (ValueError, OSError, TypeError, TelegramAPIError) as error:
        # Some integration exceptions echo their arguments, which may include secrets.
        parser.exit(2, f"Ошибка запуска ({type(error).__name__}). Проверьте аргументы и конфигурацию.\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
