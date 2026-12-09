"""Standalone Telegram operator. The browser requires explicit owner activation."""
import argparse
import asyncio
import logging
from pathlib import Path

from .dag import RuntimeJournal
from .engine import Agency
from .live_acceptance import LiveAcceptance
from .orders import OrderExecutor
from .sandbox import run_lease
from .store import Store
from .telegram import Telegram


ROOT = Path(__file__).resolve().parents[1]


def credentials(path):
    keys = {"TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_ID"}
    result = {}
    for row in path.read_text(encoding="utf-8-sig").splitlines():
        key, delimiter, value = row.partition("=")
        if delimiter and key.strip() in keys:
            result[key.strip()] = value.strip()
    token, owner = result.get("TELEGRAM_BOT_TOKEN", ""), result.get("TELEGRAM_OWNER_ID", "")
    if ":" not in token or not owner.isdecimal() or int(owner) <= 0:
        raise ValueError("Проверьте настройки Telegram в локальном .env")
    return token, int(owner)


async def serve(bot, seconds=None):
    try:
        async with asyncio.timeout(seconds):
            await bot.run()
    except TimeoutError:
        print("Telegram operator stopped at requested deadline", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int)
    args = parser.parse_args()
    # HTTP client exception text can include URLs with credentials.
    logging.disable(logging.CRITICAL)
    try:
        token, owner = credentials(ROOT / ".env")
        state = ROOT / "state"
        with run_lease(state / "telegram-operator"):
            store = Store(state / "agency.sqlite3")
            RuntimeJournal(store)
            orders = OrderExecutor(ROOT / "orders", store)
            agency = Agency(store, [], stop_file=state / "stop.flag", orders=orders, external_writes=False)
            if store.settings()["mode"] == "live_acceptance":
                from .main import single_worker

                with single_worker(state):
                    if store.settings()["mode"] == "live_acceptance":
                        agency.stop()
                        store.recover()
                        store.write("UPDATE tasks SET state='cancelled' WHERE task_key LIKE 'live/%' AND state IN ('pending','running')")
            live = LiveAcceptance(agency, state, ROOT / "skills")
            asyncio.run(serve(Telegram(token, owner, agency, orders, operator_only=True, live=live), args.seconds))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print("Telegram operator error", type(exc).__name__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
