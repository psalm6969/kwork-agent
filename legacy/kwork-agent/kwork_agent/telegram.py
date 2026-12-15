import logging
import re
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import ValidationError

from .config import CATEGORIES
from .llm import LLMError
from .models import Record
from .scheduler import Monitoring
from .service import Agent

log = logging.getLogger(__name__)
DIGITS = re.compile(r"[0-9]{1,9}")
ACTIONS = re.compile(r"^(show|regen|price|details|prepare|skip):([1-9][0-9]{0,14})$")
SETTING_HELP = """Команды
/settings — текущие настройки и пояснения
/scan — проверить сейчас, в том числе при паузе
/recent — последние карточки и неподтверждённые доставки
/price ID СУММА — изменить цену вручную
/set min_budget 1500 — минимальный бюджет, 0 допускает неизвестный
/set max_complexity 6 — максимальная сложность, 1–10
/set min_score 65 — минимальный балл, 0–100
/set interval_minutes 15 — интервал, 1–1440 минут
/set max_notifications 8 — дневной максимум, 0 отключает карточки
/set categories all — все категории или список кодов через запятую
/set model ИМЯ — выбрать модель из LLM_MODELS
/set monitoring on — возобновить мониторинг, off — поставить на паузу
"""
INT_SETTINGS = {"min_budget", "max_complexity", "min_score", "interval_minutes", "max_notifications"}


def money(value: int | None) -> str:
    return "не указан" if value is None else f"{value:,} ₽".replace(",", " ")


def buttons(record: Record) -> InlineKeyboardMarkup:
    key = record.order.project_id

    def action(text: str, name: str):
        return InlineKeyboardButton(text=text, callback_data=f"{name}:{key}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Открыть заказ", url=record.order.url)],
        [action("Показать отклик", "show"), action("Перегенерировать", "regen")],
        [action("Изменить стоимость", "price"), action("Подробный анализ", "details")],
        [action("Подготовить к отправке", "prepare"), action("Пропустить", "skip")],
    ])


def bullets(lines: list[str]) -> str:
    return "\n".join("• " + line[:180] for line in lines) or "—"


def card(record: Record, zone: ZoneInfo) -> str:
    order, result = record.order, record.analysis
    stamp = order.published_at.astimezone(zone).strftime("%d.%m.%Y %H:%M %Z") if order.published_at else "не указано"
    responses = order.responses if order.responses is not None else "не указано"
    prefix = "ТЕСТОВЫЙ ПРОЕКТ\n" if order.demo else ""
    if record.state == "uncertain":
        prefix += "Доставка исходной карточки не подтверждена\n"
    return (f"{prefix}{order.title}\n\nБюджет {money(order.budget_rub)} · откликов {responses}\n"
            f"Публикация {stamp}\nОценка {record.rank.score}/100 · {result.hours:g} ч · срок {result.days} дн.\n"
            f"Рекомендуемая цена {money(record.price)}\n\nПлан\n{bullets(result.plan)}\n\n"
            f"Черновик\n{record.draft or 'Перегенерируйте отклик после изменения цены.'}\n\n{order.url}")


def details(record: Record) -> str:
    analysis = record.analysis
    profit = record.rank.profit_rub
    return (f"{record.order.title}\n\n{CATEGORIES[analysis.category]}\n"
            f"Применимость ИИ {analysis.ai_feasibility}% · сложность {analysis.complexity}/10\n"
            f"Трудозатраты {analysis.hours:g} ч · срок {analysis.days} дн.\n"
            f"Конкуренция {record.rank.competition}\n"
            f"Остаток после расходов и оценки труда при цене {money(record.rank.quote_rub)}: {money(profit)}\n"
            f"Прямые расходы {money(analysis.direct_cost_rub)}\n\n"
            f"Ручная работа\n{analysis.manual_work}\n\nИнструменты\n{bullets(analysis.tools)}\n\n"
            f"Риски\n{bullets(analysis.risks)}")


def copy_button(record: Record):
    from aiogram.types import CopyTextButton

    text = record.draft
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Скопировать отклик", copy_text=CopyTextButton(text=text))],
        [InlineKeyboardButton(text="Открыть заказ", url=record.order.url)],
    ])


def build_dispatcher(agent: Agent, monitoring: Monitoring) -> Dispatcher:
    owner = agent.config.telegram_owner_id
    zone = ZoneInfo(agent.config.timezone)
    router = Router()
    router.message.filter(F.chat.type == "private")

    async def safe_handler(handler, event, data):
        try:
            return await handler(event, data)
        except Exception as error:
            log.error("Telegram handler failed (%s)", type(error).__name__)

    router.message.outer_middleware(safe_handler)
    router.callback_query.outer_middleware(safe_handler)

    if not owner:
        @router.message(Command("start"))
        async def setup(message: Message):
            if message.from_user:
                await message.answer(f"Ваш Telegram ID: {message.from_user.id}\n"
                                     "Добавьте его в TELEGRAM_OWNER_ID и перезапустите агента.")

        dispatcher = Dispatcher()
        dispatcher.include_router(router)
        return dispatcher

    router.message.filter(F.from_user.id == owner, F.chat.id == owner)
    router.callback_query.filter(F.from_user.id == owner)

    @router.message(Command("start", "settings"))
    async def settings(message: Message):
        prefs = agent.prefs()
        values = "\n".join(f"{key} = {', '.join(value) if isinstance(value, list) else value}"
                           for key, value in prefs.model_dump().items())
        categories = "\n".join(f"{key} — {label}" for key, label in CATEGORIES.items())
        await message.answer(f"{values}\n\n{SETTING_HELP}\nКатегории\n{categories}\n\n"
                             f"Модели: {', '.join(agent.config.models)[:700]}")

    @router.message(Command("set"))
    async def set_value(message: Message, command: CommandObject):
        parts = (command.args or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Формат /set параметр значение. Список команд в /settings.")
            return
        key, raw = parts
        try:
            if key in INT_SETTINGS and DIGITS.fullmatch(raw):
                value = int(raw)
            elif key == "monitoring" and raw in ("on", "off"):
                value = raw == "on"
            elif key == "model" and raw in agent.config.models:
                value = raw
            elif key == "categories":
                value = list(CATEGORIES) if raw == "all" else list(dict.fromkeys(
                    item.strip() for item in raw.split(",") if item.strip()
                ))
                if not value or any(item not in CATEGORIES for item in value):
                    raise ValueError
            else:
                raise ValueError
            agent.store.set_pref(key, value, agent.config.models[0])
        except (ValueError, ValidationError):
            await message.answer("Проверьте параметр и диапазон в /settings.")
            return
        if key in {"interval_minutes", "monitoring"}:
            monitoring.configure(immediately=key == "monitoring" and value)
        await message.answer(f"Настройка {key} сохранена.")

    @router.message(Command("scan"))
    async def scan(message: Message):
        if agent.lock.locked():
            await message.answer("Проверка уже идёт.")
            return
        await message.answer("Проверяю очередь проектов.")
        try:
            records = await agent.run(monitoring.notify, force=True)
        except Exception as error:
            log.error("On-demand scan failed (%s)", type(error).__name__)
            await message.answer("Проверка прервалась. Подробности в журнале.")
            return
        await message.answer(f"Новых отправленных карточек: {len(records)}.")

    @router.message(Command("recent"))
    async def recent(message: Message):
        records = [r for r in agent.store.recent() if r.order.demo == (agent.config.source == "demo")]
        if not records:
            await message.answer("Карточек пока нет.")
            return
        for record in records:
            await message.answer(card(record, zone), reply_markup=buttons(record),
                                 link_preview_options={"is_disabled": True})

    @router.message(Command("price"))
    async def set_price(message: Message, command: CommandObject):
        parts = (command.args or "").split()
        if (len(parts) != 2 or not re.fullmatch(r"[1-9][0-9]{0,14}", parts[0])
                or not DIGITS.fullmatch(parts[1]) or not 1 <= int(parts[1]) <= 100_000_000):
            await message.answer("Формат /price ID СУММА. Укажите целое число рублей.")
            return
        record = agent.store.record(parts[0])
        if not record or record.order.demo != (agent.config.source == "demo"):
            await message.answer("Карточка недоступна.")
            return
        price = int(parts[1])
        if not agent.store.change_price(parts[0], price):
            await message.answer("Карточка недоступна.")
            return
        updated = agent.store.record(parts[0])
        await message.answer(card(updated, zone), reply_markup=buttons(updated),
                             link_preview_options={"is_disabled": True})

    @router.callback_query(F.data.regexp(ACTIONS))
    async def handle(query: CallbackQuery):
        if not isinstance(query.message, Message) or query.message.chat.id != owner:
            await query.answer()
            return
        action, key = ACTIONS.fullmatch(query.data).groups()
        record = agent.store.record(key)
        if (not record or record.state in {"skipped", "new", "sending"}
                or record.order.demo != (agent.config.source == "demo")):
            await query.answer("Карточка недоступна", show_alert=True)
            return
        await query.answer("Готовлю новый вариант…" if action == "regen" else None)
        message = query.message
        if action == "regen":
            try:
                draft = await agent.regenerate(record)
            except LLMError as error:
                await message.answer(str(error))
                return
            await message.answer(draft)
        elif action == "show":
            await message.answer(record.draft or "Перегенерируйте отклик после изменения цены.")
        elif action == "details":
            await message.answer(details(record))
        elif action == "price":
            await message.answer(f"Текущая цена {money(record.price)}.\nКоманда /price {key} СУММА")
        elif action == "skip":
            if agent.store.mark(record, "skipped"):
                await message.edit_reply_markup(reply_markup=None)
                await message.answer("Заказ пропущен.")
        elif action == "prepare":
            if not record.draft:
                await message.answer("Перегенерируйте отклик после изменения цены.")
                return
            if agent.store.mark(record, "prepared"):
                await message.answer(f"Проверьте текст, скопируйте отклик и отправьте его на Kwork вручную.\n"
                                     f"Цена в форме {money(record.price)} · срок {record.analysis.days} дн.\n\n"
                                     f"{record.draft}", reply_markup=copy_button(record))

    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    return dispatcher


def notifier(bot: Bot, agent: Agent):
    async def send(record: Record) -> int:
        result = await bot.send_message(agent.config.telegram_owner_id, card(record, ZoneInfo(agent.config.timezone)),
                                        reply_markup=buttons(record), link_preview_options={"is_disabled": True})
        return result.message_id

    return send
