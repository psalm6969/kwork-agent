"""Owner-only Telegram transport. Startup does not enable external writes."""
import asyncio
from datetime import date
from datetime import datetime, timedelta, timezone
import json
import re
import secrets
import sqlite3
import time
from uuid import uuid4

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, FSInputFile,
                           KeyboardButton, ReplyKeyboardMarkup)

from .store import day_start, now
from .approvals import Actions, OPERATIONS

MENU = (
    ("Статистика", "dashboard"), ("Проекты", "projects"), ("Отклики", "offers"),
    ("Заказы", "orders"), ("Сообщения", "messages"), ("Агенты", "agents"),
    ("Финансы", "finance"), ("Расход лимитов", "usage"), ("Настройки", "settings"),
    ("Задачи", "tasks"), ("Подтверждения", "approvals"), ("Отчёт", "report"), ("Sandbox", "sandbox"),
    ("Остановка", "stop"), ("Справка", "help"),
)
OPERATOR = {key for _, key in MENU} | {"start", "logs", "set", "action", "request_action", "offer_review",
                                       "acquisition", "queues", "agent", "task", "why", "pause", "manual", "drain", "file",
                                       "modes", "connects", "live", "scout", "scout_settings", "scout_history"}
QUICK_MENU = (
    (("🔎 Поиск заказов", "scout"), ("📨 Отклики", "offers")),
    (("📝 Черновики", "offer_review"), ("💳 Коннекты", "connects")),
    (("📊 Статус", "dashboard"), ("⚙️ Настройки", "scout_settings")),
    (("🛑 Стоп", "stop"), ("☰ Все разделы", "menu")),
)
RECEIPT_LABEL = "Отправка Kwork подтверждена"
BOUNDS = {"min_budget": (500, 10_000_000), "daily_offers": (0, 30),
          "journal_retention_days": (1, 365), "max_active_orders": (1, 5), "scan_minutes": (5, 1440),
          "notify_minutes": (5, 1440), "max_ai_concurrency": (1, 16),
          "scout_depth": (1, 10)}


def owner_only(owner, user_id, chat_type):
    return user_id == owner and chat_type == "private"


def lines(rows, formatter, empty="Записей пока нет."):
    return "\n".join(formatter(row) for row in rows)[:3700] if rows else empty


class Telegram:
    def __init__(self, token, owner, agency, orders, *, sandbox_only=False, operator_only=False, live=None):
        self.bot = Bot(token)
        self.owner = owner
        self.agency = agency
        self.store = agency.store
        self.orders = orders
        self.sandbox_only = sandbox_only
        self.operator_only = operator_only
        self.live = live
        self.live_challenge = None
        self.sandbox_running = False
        self.active_sandbox = None
        self.activation = None
        self.router = Router()
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(self.router)
        self.last_event = self.store.settings()["telegram_event_cursor"]
        self.last_notice = None
        self.last_receipt_failure = None
        self.notification_lock = asyncio.Lock()
        self.register()

    def keyboard(self):
        from .operator_panels import home

        return home()

    @staticmethod
    def quick_keyboard():
        return ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text=label) for label, _ in row] for row in QUICK_MENU],
            resize_keyboard=True, is_persistent=True,
        )

    def register(self):
        commands = [key for _, key in MENU] + [
            "start", "logs", "auto", "manual", "semi", "pause", "resume", "scan", "reconcile",
            "set", "file", "order_add", "order_run", "message_add", "finance_add", "offer_review", "offer_decide", "action", "request_action",
            "acquisition", "queues", "agent", "task", "why", "drain", "modes", "connects", "live", "scout",
            "scout_settings", "scout_history",
        ]
        self.router.message.register(self.dispatch, Command(*commands))
        self.router.callback_query.register(self.callback, F.data.startswith(("go:", "auto:", "act:", "hub:", "ops:", "live:")))
        self.router.message.register(self.natural, F.text)

    async def dispatch(self, message: Message, command: CommandObject):
        if message.from_user and owner_only(self.owner, message.from_user.id, message.chat.type):
            await self.run_command(message, command.command.lower(), command.args or "")
            if self.operator_only:
                self.store.event("Telegram: команда владельца выполнена", command.command.lower()[:40])

    async def callback(self, call: CallbackQuery):
        message = call.message
        if not isinstance(message, Message) or not owner_only(self.owner, call.from_user.id, message.chat.type):
            await call.answer()
            return
        await call.answer()
        prefix, value = (call.data or ":").split(":", 1)
        if prefix == "go" and value in OPERATOR:
            await self.run_command(message, value, "")
        elif prefix == "hub":
            from .operator_panels import GROUPS, keyboard

            if value == "home":
                await message.answer("Панель агентства", reply_markup=self.keyboard())
            elif value in GROUPS:
                title, buttons = GROUPS[value]
                await message.answer(title, reply_markup=keyboard([(label, f"go:{key}") for label, key in buttons]))
        elif prefix == "ops" and (not self.sandbox_only or value.startswith(("sandbox:", "sandbox_file:"))):
            await self.operator_callback(message, value)
        elif prefix == "live" and self.live:
            await self.live_callback(message, value)
        elif prefix == "act" and not self.sandbox_only:
            decision, _, key = value.partition(":")
            if decision == "view":
                await self.action_details(message, key)
            elif decision in {"approve", "reject"} and re.fullmatch(r"[a-f0-9]{32}", key):
                changed = Actions(self.store).decide(key, decision == "approve", self.owner)
                if changed:
                    self.store.event("Владелец рассмотрел внешнее действие", f"{key} {decision}")
                await message.answer("Решение сохранено в SQLite." if changed else "Запрос истёк или уже рассмотрен.")
        elif prefix == "auto" and not self.operator_only:
            challenge = self.activation
            self.activation = None
            if not challenge or value != challenge[0] or time.monotonic() > challenge[1]:
                await message.answer("Подтверждение устарело. Снова вызовите /auto.")
                return
            await message.answer("FULL AUTO включён для новых откликов." if self.agency.activate()
                                 else "Активация пока недоступна. Проверьте статус /dashboard.")

    async def natural(self, message: Message):
        if not message.from_user or not owner_only(self.owner, message.from_user.id, message.chat.type):
            return
        value = (message.text or "").lower().strip()
        if not self.sandbox_only:
            shortcut = next((key for row in QUICK_MENU for label, key in row if label.lower() == value), None)
            if shortcut == "menu":
                await message.answer("Все разделы", reply_markup=self.keyboard())
                return
            if shortcut:
                await self.run_command(message, shortcut, "")
                return
        budget = re.search(r"минимальн\w*\s+бюджет\D*(\d+)", value)
        topic = re.search(r"ищи только (?:заказы по )?([\w .-]{2,40})$", value)
        if budget:
            await self.run_command(message, "set", f"min_budget {budget[1]}")
        elif topic:
            await self.run_command(message, "set", f"allow_topics {topic[1]}")
        elif "останови поиск" in value:
            self.store.control("role", "Scout", True)
            await message.answer("Поиск поставлен на паузу.")
        elif "законч" in value and "приостанов" in value:
            await self.run_command(message, "drain", "")
        elif "почему" in value and "отклон" in value:
            await self.run_command(message, "why", next(iter(re.findall(r"\b\d{3,}\b", value)), ""))
        elif "готовый файл" in value:
            suffix = re.search(r"файл\s+([A-Za-z0-9_-]+)", value)
            await self.run_command(message, "file", suffix[1] if suffix else "")
        elif "прибыльные проекты" in value:
            await self.run_command(message, "projects", "budget")
        elif "затрат" in value or "лимит" in value:
            await self.run_command(message, "usage", "")
        elif "переписк" in value:
            await self.run_command(message, "messages", "")
        elif "что сейчас делает" in value:
            from .dag import ROLES
            role = next((name for name in ROLES if re.search(rf"\b{re.escape(name.lower())}\b", value)), "")
            await self.run_command(message, "agent" if role else "agents", role)
        else:
            await message.answer("Используйте меню или /help. Изменение настроек доступно через /set.")

    async def run_command(self, message, command, args):
        if self.operator_only and command not in OPERATOR:
            await message.answer("Изолированная панель Telegram. Управление подключением Kwork недоступно.")
            return
        if self.operator_only and command == "help":
            await message.answer(
                "Откройте раздел в меню. Команды с аргументами доступны в любой момент.\n"
                "/agents RUN и /usage RUN — сохранённый запуск Sandbox\n"
                "/messages ID — переписка по локальному заказу\n"
                "/report 7 — отчёт за 7 дней\n"
                "/set min_budget 1000 — изменить нижнюю границу бюджета\n"
                "/file ID — получить проверенный файл\n"
                "/request_action — подготовить решение по внешней операции",
                reply_markup=self.keyboard(),
            )
            return
        if command in {"agent", "queues", "task", "acquisition", "why"} and not self.sandbox_only:
            await self.operator_screen(message, command, args)
            return
        if command == "drain" and not self.sandbox_only:
            if self.agency.stopped() or self.store.settings()["halted"]:
                await message.answer("Рабочий процесс остановлен. Пауза сохранена.")
            elif self.store.settings()["paused"]:
                await message.answer("Очередь уже на паузе. Сначала подтвердите продолжение работы.")
            else:
                self.store.update(draining=True)
                await message.answer("Новые проекты и заказы приостановлены. Очередь текущих заказов будет обработана.")
            return
        if command == "sandbox":
            await self.sandbox_command(message, args)
            return
        if command == "modes" and not self.sandbox_only:
            from .operator_panels import keyboard

            buttons = [("DRY RUN", "go:manual"), ("Sandbox FULL AUTO", "go:sandbox"), ("CLIENT_ACQUISITION", "go:acquisition")]
            if self.live:
                buttons.append(("Живая приёмка Kwork", "go:live"))
            await message.answer("Доступные контуры", reply_markup=keyboard(buttons))
            return
        if command == "live" and self.live:
            from .operator_panels import keyboard

            await message.answer(self.live.status(), reply_markup=keyboard(
                [("Подготовить запуск", "live:prepare"), ("Остановить", "live:stop")]))
            return
        if command == "connects" and not self.sandbox_only:
            evidence = re.fullmatch(r"resolve\s+(\d{1,20})\s+not_sent", args.strip())
            if evidence:
                resolved = self.store.reconcile_owner_no_debit(evidence[1])
                await message.answer("Резерв снят, повтор по проекту остаётся запрещён." if resolved else
                                     "Подходящая неопределённая попытка с резервом не найдена.")
                return
            if args:
                match = re.fullmatch(r"set\s+(\d{1,2})\s+(\d{4}-\d{2}-\d{2})", args.strip())
                if not match:
                    await message.answer("После сверки кабинета: /connects set ОСТАТОК ГГГГ-ММ-ДД")
                    return
                try:
                    self.store.confirm_kwork_connects(int(match[1]), match[2], source="telegram_owner")
                except ValueError as exc:
                    await message.answer(str(exc))
                    return
            wallet = self.store.kwork_connects()
            if not wallet:
                await message.answer("Остаток бесплатных коннектов Kwork неизвестен. /connects set ОСТАТОК ГГГГ-ММ-ДД")
                return
            suffix = "\nОтправка ждёт повторной сверки кабинета." if wallet["needs_check"] else ""
            await message.answer(f"Бесплатные коннекты Kwork · {wallet['remaining']}/30\n"
                                 f"Резерв · {wallet['reserved']} · для отправки · {wallet['available']}\n"
                                 f"Обновление · {wallet['renew_on']}{suffix}\n"
                                 "Коррекция после сверки: /connects set ОСТАТОК ГГГГ-ММ-ДД")
            return
        if self.sandbox_only:
            await message.answer("Telegram подключён только к Sandbox. Команды: /sandbox list, /sandbox run ID, /sandbox status RUN.")
            return
        if command == "start":
            self.store.event("Telegram: владелец подтверждён")
            await message.answer("Kwork AI Agency", reply_markup=self.quick_keyboard())
            return
        if command == "auto":
            if not self.store.settings()["mvp_verified"] or self.agency.stopped():
                await message.answer("Активация пока недоступна. Сначала завершите проверку MVP.")
                return
            code = secrets.token_urlsafe(12)
            self.activation = code, time.monotonic() + 120
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Активировать отправку новых откликов", callback_data=f"auto:{code}")
            ]])
            await message.answer("Подтвердите режим. Новые подходящие отклики смогут отправляться автоматически.", reply_markup=keyboard)
            return
        if command in {"manual", "semi", "pause", "resume", "stop"}:
            self.activation = None
            self.live_challenge = None
            if self.live and self.live.task and not self.live.task.done() and command in {"manual", "pause", "stop"}:
                self.live.stop()
                if command == "stop" and self.active_sandbox:
                    self.active_sandbox.agency.stop()
                await message.answer(self.live.status())
                return
            if command == "stop":
                if self.active_sandbox:
                    self.active_sandbox.agency.stop()
                self.agency.stop()
            elif command == "resume":
                self.agency.resume()
            elif command == "pause":
                self.store.update(paused=True, draining=False)
            else:
                self.store.update(mode="semi_auto" if command == "semi" else "dry_run", auto_since="")
            await message.answer(self.status())
            return
        if command == "scan":
            if self.agency.scout_stopped():
                await message.answer("Scout остановлен или находится на паузе. Поиск не запускался.")
                return
            await message.answer("Проверяю биржу.")
            mode = args.strip().lower()
            if mode and mode not in {"initial", "incremental"}:
                await message.answer("Доступны /scan initial и /scan incremental.")
                return
            total, suitable = await self.agency.scan(mode=mode or None)
            report = self.agency.last_scout_report
            if not report or report.mode != "initial":
                self.agency.schedule_analysis()
            await message.answer(report.text() if report else f"Карточек {total}. Прошли фильтр {suitable}.")
            return
        if command == "reconcile":
            await message.answer(f"Подтверждено по истории: {await self.agency.reconcile()}.")
            return
        if command == "set":
            await message.answer(self.change(args))
            return
        if command == "approvals":
            actions = Actions(self.store)
            rows = actions.recent()
            text = lines(rows, lambda row: f"{OPERATIONS[row['kind']]} · {row['platform']}/{row['target']} · {row['state']}",
                         "Запросов подтверждения пока нет.")
            buttons = [[InlineKeyboardButton(text=f"{row['kind']} {row['target']}", callback_data=f"act:view:{row['id']}")]
                       for row in rows if row["state"] == "pending"]
            await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)
            return
        if command == "action":
            await self.action_details(message, args.strip())
            return
        if command == "request_action":
            try:
                key = await self.request_action(args)
                await self.action_details(message, key)
            except (ValueError, RuntimeError, OSError, KeyError) as exc:
                await message.answer(str(exc)[:250])
            return
        if command == "offer_review":
            await message.answer(lines(self.store.query("""SELECT * FROM offers WHERE status IN ('draft','approved')
                ORDER BY changed_at DESC LIMIT 5"""), lambda row: f"{row['platform']}/{row['project_id']} · {row['status']} · "
                    f"{row['price']} ₽ · {row['days']} дн.\n{row['title']}\n{row['body']}"))
            return
        if command == "offer_decide":
            parts = args.split()
            if len(parts) != 2 or not re.fullmatch(r"[\w-]+/[\w-]+", parts[0]) or parts[1] not in {"approve", "reject"}:
                await message.answer("Формат /offer_decide площадка/ID approve|reject")
                return
            platform, project = parts[0].split("/", 1)
            changed = self.store.decide_offer(platform, project, parts[1] == "approve", self.agency.stopped)
            await message.answer("Решение сохранено в очереди SEMI AUTO." if changed else "Черновик недоступен для решения.")
            return
        if command in {"order_add", "order_run", "message_add", "finance_add"}:
            try:
                await message.answer(await self.local_record(command, args))
            except (ValueError, OSError, RuntimeError) as exc:
                await message.answer(str(exc)[:300])
            return
        if command == "file":
            from .orders import OrderError
            try:
                if not args.strip():
                    await message.answer("Укажите ID локального заказа. Список находится в разделе «Заказы».")
                    return
                if self.agency.stopped() or self.store.settings()["halted"]:
                    raise OrderError("Передача остановлена")
                path = self.orders.prepare_delivery(args.strip(), approved=True)
                await message.answer_document(FSInputFile(path), caption="Файл прошёл локальную сверку.")
            except OrderError as exc:
                await message.answer(str(exc))
            return
        try:
            from .dag import ROLES
            from .operator_panels import keyboard

            buttons = [(role, f"ops:agent:{role}") for role in ROLES] if command == "agents" and not args else []
            if command == "tasks" and not args:
                buttons = [(f"Задача #{r['id']}", f"ops:task:{r['id']}") for r in self.store.query(
                    "SELECT id FROM tasks WHERE state IN ('pending','held','running') ORDER BY priority,id LIMIT 10")]
                buttons.append(("Управление очередями", "go:queues"))
            if command == "settings":
                buttons = [(f"Codex ×{n}", f"ops:concurrency:{n}") for n in (1, 2, 3)]
            elif command == "report":
                buttons = [(f"{n} дн.", f"ops:report:{n}") for n in (1, 7, 30)]
            elif command == "scout":
                buttons = [("Настройки Scout", "go:scout_settings"), ("История отказов", "go:scout_history")]
                if not self.operator_only:
                    buttons.insert(0, ("Запустить поиск", "ops:scout_scan:now"))
            elif command == "offers":
                buttons = [(f"Отклик №{r['project_id']}", f"ops:sent_offer:{r['project_id']}") for r in self.store.query(
                    "SELECT project_id FROM offers WHERE platform='kwork' AND status='sent' "
                    "AND attempted_at IS NOT NULL ORDER BY changed_at DESC LIMIT 12")
                    if re.fullmatch(r"\d{1,20}", r["project_id"])]
            elif command == "scout_settings":
                from .portfolio_catalog import DIRECTIONS

                from .scout import SCOUT_RUBRICS

                settings = self.store.settings()
                priorities = settings["scout_categories"]
                buttons = [("INITIAL SCAN", "ops:scout_mode:initial"), ("INCREMENTAL SCAN", "ops:scout_mode:incremental")]
                buttons += [(f"{'✓ ' if key == settings['scout_rubrics'] else ''}Рубрики · {title}", f"ops:scout_rubrics:{key}")
                            for key, title in SCOUT_RUBRICS.items()]
                buttons += [(f"Глубина {n}", f"ops:scout_depth:{n}") for n in (1, 3, 5, 10)]
                buttons += [(f"Каждые {n} мин.", f"ops:scout_interval:{n}") for n in (5, 10, 15, 30)]
                buttons += [(f"{'✓ ' if key in priorities else ''}{title}", f"ops:scout_category:{key}")
                            for key, title in DIRECTIONS.items()]
            await message.answer(self.panel(command, args), reply_markup=keyboard(buttons))
        except (ValueError, sqlite3.Error):
            await message.answer("Не удалось прочитать выбранный журнал. Проверьте ID запуска Sandbox.")

    async def live_callback(self, message, value):
        from .operator_panels import keyboard

        if value == "stop":
            self.live_challenge = None
            self.live.stop()
            await message.answer(self.live.status())
        elif value == "cancel":
            self.live_challenge = None
            await self.run_command(message, "live", "")
        elif value == "prepare":
            code = secrets.token_urlsafe(12)
            self.live_challenge = code, time.monotonic() + 120
            await message.answer(
                "Живая приёмка на 30 минут. Откроется выбранный браузер с отдельным профилем Kwork. "
                "Возможен один автоматический отклик после проверки ТЗ, истории и бесплатного списания. "
                "Операции с перепиской, вложениями и сдачей закрыты. "
                "Kwork ограничивает автоматизацию. Playwright не одобрен площадкой, возможна блокировка аккаунта.",
                reply_markup=keyboard([("Подтверждаю запуск и риск", f"live:arm:{code}"), ("Отмена", "live:cancel")]),
            )
        elif value.startswith("arm:"):
            challenge = self.live_challenge
            self.live_challenge = None
            if not challenge or time.monotonic() >= challenge[1] or not secrets.compare_digest(value[4:], challenge[0]):
                await message.answer("Подтверждение истекло. Подготовьте запуск заново.")
                return

            async def notify(text):
                await self.bot.send_message(self.owner, text)

            if self.live.start(notify):
                await message.answer("Ограниченная живая приёмка запускается. Для экстренной остановки используйте /stop.")
            else:
                await message.answer("Предыдущая сессия ещё завершает работу.")

    async def operator_callback(self, message, value):
        from .dag import ROLES

        operation, _, key = value.partition(":")
        if operation in {"sent_offer", "sent_text"} and re.fullmatch(r"\d{1,20}", key) and not self.sandbox_only:
            rows = self.store.query("""SELECT * FROM events WHERE label=? AND json_extract(info,'$.id')=?
                                      ORDER BY id DESC LIMIT 1""", (RECEIPT_LABEL, key))
            if not rows:
                await message.answer("Подтверждённый отклик не найден.")
                return
            if operation == "sent_offer":
                await message.answer(self.notification_text(rows[0]), reply_markup=self.notification_keyboard(rows[0]))
            else:
                body = json.loads(rows[0]["info"]).get("body")
                if not body:
                    await message.answer("Сохранённый текст отсутствует.")
                    return
                await message.answer(f"Отправленный текст · №{key}")
                for start in range(0, len(body), 3500):
                    await message.answer(body[start:start + 3500])
        elif operation == "agent" and key in ROLES:
            await self.operator_screen(message, "agent", key)
        elif operation in {"role_on", "role_off"} and key in ROLES:
            self.store.control("role", key, operation == "role_off")
            await self.operator_screen(message, "agent", key)
        elif operation in {"pause_queue", "resume_queue"} and key in {"order", "analyze"}:
            self.store.control("queue", key, operation == "pause_queue")
            await self.operator_screen(message, "queues", "")
        elif operation == "concurrency" and key in {"1", "2", "3"}:
            await message.answer(self.change(f"max_ai_concurrency {key}"))
        elif operation == "report" and key in {"1", "7", "30"}:
            await self.run_command(message, "report", key)
        elif operation == "scout_mode" and key in {"initial", "incremental"}:
            self.store.update(scout_mode=key)
            await self.run_command(message, "scout_settings", "")
        elif operation == "scout_scan" and key == "now" and not self.operator_only and not self.sandbox_only:
            await self.run_command(message, "scan", "")
        elif operation == "scout_rubrics" and key in {"favorites", "all"}:
            self.store.update(scout_rubrics=key)
            await self.run_command(message, "scout_settings", "")
        elif operation == "scout_depth" and key in {"1", "3", "5", "10"}:
            self.store.update(scout_depth=int(key))
            await self.run_command(message, "scout_settings", "")
        elif operation == "scout_interval" and key in {"5", "10", "15", "30"}:
            self.store.update(scan_minutes=int(key))
            await self.run_command(message, "scout_settings", "")
        elif operation == "scout_category":
            from .portfolio_catalog import DIRECTIONS

            if key in DIRECTIONS:
                priorities = self.store.settings()["scout_categories"]
                self.store.update(scout_categories=[item for item in priorities if item != key] if key in priorities else [*priorities, key])
                await self.run_command(message, "scout_settings", "")
        elif operation == "sandbox" and key in {"05", "16", "21"}:
            await self.sandbox_command(message, f"run {key}")
        elif operation == "sandbox_file" and re.fullmatch(r"tg-[A-Za-z0-9_-]{1,52}", key):
            await self.sandbox_command(message, f"file {key}")
        elif operation == "draft" and re.fullmatch(r"[A-Za-z0-9_-]{1,60}", key):
            await self.operator_screen(message, "acquisition", key)
        elif operation in {"task", "hold", "resume", "raise", "lower"} and key.isdecimal() and len(key) <= 10:
            if operation != "task" and not self.store.control_task(int(key), operation):
                await message.answer("Состояние задачи уже изменилось. Обновите список.")
            await self.operator_screen(message, "task", key)

    async def operator_screen(self, message, command, args):
        from .dag import ROLES, RuntimeJournal
        from .operator_panels import agent_info, keyboard

        item = args.strip()
        buttons = []
        if command == "agent":
            if item not in ROLES:
                await self.run_command(message, "agents", "")
                return
            RuntimeJournal(self.store)
            text = agent_info(self.store, item)
            paused = self.store.control_paused("role", item)
            buttons.append(("Возобновить роль" if paused else "Приостановить роль", f"ops:role_{'on' if paused else 'off'}:{item}"))
            buttons.append(("Все агенты", "go:agents"))
        elif command == "queues":
            rows = self.store.query("SELECT kind,state,count(*) AS n FROM tasks GROUP BY kind,state ORDER BY kind,state")
            text = lines(rows, lambda r: f"{r['kind']} · {r['state']} · {r['n']}", "Очереди пусты.")
            for key, name in (("order", "Заказы"), ("analyze", "Анализ")):
                paused = self.store.control_paused("queue", key)
                buttons.append((f"{name} · {'возобновить' if paused else 'пауза'}", f"ops:{'resume' if paused else 'pause'}_queue:{key}"))
        elif command == "task":
            rows = self.store.query("SELECT id,kind,task_key,state,priority,attempts,available_at FROM tasks WHERE id=?",
                                    (int(item),)) if item.isdecimal() and len(item) <= 10 else []
            if not rows:
                await self.run_command(message, "tasks", "")
                return
            r = rows[0]
            text = f"Задача #{r['id']}\n{r['task_key']}\nСостояние · {r['state']}\nПриоритет · {r['priority']}\nПопытки · {r['attempts']}"
            if r["state"] in {"pending", "held"}:
                buttons = [("Отложить" if r["state"] == "pending" else "Вернуть в очередь",
                            f"ops:{'hold' if r['state'] == 'pending' else 'resume'}:{item}"),
                           ("Выше", f"ops:raise:{item}"), ("Ниже", f"ops:lower:{item}")]
            buttons.append(("Все задачи", "go:tasks"))
        elif command == "acquisition":
            from .acquisition import DATABASE, cards
            from .telegram_views import ReadOnlyStore

            if not DATABASE.is_file():
                text = "CLIENT_ACQUISITION ожидает разрешения владельца. Черновиков пока нет."
            else:
                queue = ReadOnlyStore(DATABASE)
                if item:
                    row = next((r for r in cards(queue) if r["platform"] == "kwork" and r["id"] == item and r["state"] == "draft"), None)
                    text = ("Черновик устарел или отсутствует." if row is None else
                            f"{row['title']}\n{row['url']}\nБюджет до {row['budget']} ₽ · срок для обсуждения {row['days']} дн.\n\n{row['draft']}")
                    buttons.append(("К списку проектов", "go:acquisition"))
                else:
                    rows = cards(queue)
                    text = lines(rows, lambda r: f"{r['id']} · {r['title']} · {r['budget']} ₽ · {r['score']}/100\n"
                                 f"{r['complexity']} · {r['perspective']}", "Свежих проектов в локальном снимке нет.")
                    buttons = [(f"Черновик #{r['id']}", f"ops:draft:{r['id']}") for r in rows if r['state'] == 'draft']
        else:
            rows = self.store.query("SELECT id,title,status,reason FROM projects WHERE id=? ORDER BY last_seen DESC LIMIT 3", (item,)) if item else []
            text = lines(rows, lambda r: f"{r['id']} · {r['title']} · {r['status']}\n{r['reason']}", "Укажите ID проекта из раздела «Проекты».")
            buttons.append(("Проекты", "go:projects"))
        await message.answer(text[:3700], reply_markup=keyboard(buttons))

    async def request_action(self, args):
        from .market_orders import MarketOrders

        method, _, tail = args.strip().partition(" ")
        bridge = MarketOrders(self.agency)
        if method == "message":
            parts = tail.split(maxsplit=2)
            if len(parts) == 3 and parts[0] in {"order", "thread"}:
                return bridge.stage_message("kwork", *parts)
        elif method == "delivery" and tail and " " not in tail:
            return await bridge.stage_fresh_delivery("kwork", tail)
        elif method == "download" and len(tail.split()) == 2:
            return bridge.stage_download("kwork", *tail.split())
        raise ValueError("Формат /request_action message order|thread ID текст, delivery ID, download ID ID_файла")

    async def action_details(self, message, key):
        row = Actions(self.store).get(key) if re.fullmatch(r"[a-f0-9]{32}", key) else None
        if not row:
            await message.answer("Запрос подтверждения не найден.")
            return
        payload = row["payload"]
        text = f"{OPERATIONS[row['kind']]} · {row['platform']}/{row['target']}\n{row['state']} · {row['expires_at']}\n"
        if row["detail"]:
            text += f"{row['detail']}\n"
        text += "\n".join(f"{name}: {payload[name]}" for name in ("text", "name", "sha256", "order_id") if name in payload)
        markup = None
        if row["state"] == "pending" and row["expires_at"] > now():
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить это действие", callback_data=f"act:approve:{key}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"act:reject:{key}"),
            ]])
        await message.answer(text[:3800], reply_markup=markup)

    async def sandbox_command(self, message, args):
        from .sandbox import SANDBOX_ROOT, SandboxRun, accepted_artifact, read_status, run_lease
        from .sandbox_cases import BY_ID, CASES
        from .operator_panels import keyboard
        from .orders import OrderError

        parts = args.strip().split()
        if not parts or parts == ["list"]:
            await message.answer("Тестовые задания (Sandbox)\n" + "\n".join(
                f"{case.id} · {case.title}" for case in CASES
            ) + "\nЗапуск /sandbox run ID. История /sandbox status RUN. Продолжение /sandbox resume RUN.",
                                 reply_markup=keyboard([("Очистка Excel", "ops:sandbox:05"),
                                                        ("Заказ с доработкой", "ops:sandbox:16"),
                                                        ("Восстановление", "ops:sandbox:21")]))
            return
        if len(parts) == 2 and parts[0] in {"status", "file"} and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,55}", parts[1]):
            root = (SANDBOX_ROOT / parts[1]).resolve()
            if root.parent != SANDBOX_ROOT.resolve() or not (root / "sandbox.sqlite3").is_file():
                await message.answer("Тестовый запуск не найден.")
                return
            if parts[0] == "file":
                try:
                    artifact = accepted_artifact(root)
                    if artifact.stat().st_size > 20_000_000:
                        raise OrderError("Файл превышает лимит Telegram-панели")
                    await message.answer_document(FSInputFile(artifact), caption="Принятый результат Sandbox")
                except (OrderError, OSError):
                    await message.answer("Проверенный файл Sandbox недоступен.")
                return
            status = read_status(root)
            await message.answer(f"Sandbox {parts[1]} · {status['stage']} · версия {status['revision']}\n"
                                 + " → ".join(status["events"]))
            return
        resume = len(parts) == 2 and parts[0] == "resume" and bool(re.fullmatch(r"tg-[A-Za-z0-9_-]{1,52}", parts[1]))
        if not resume and (len(parts) != 2 or parts[0] != "run" or parts[1] not in BY_ID):
            await message.answer("Вызовите /sandbox list и затем /sandbox run ID.")
            return
        if self.sandbox_running:
            await message.answer("Один тестовый заказ уже выполняется.")
            return
        if not (self.sandbox_only or self.operator_only) and self.agency.stopped():
            await message.answer("Основной процесс остановлен. Для Sandbox доступен отдельный процесс.")
            return
        self.sandbox_running = True
        try:
            name = parts[1] if resume else f"tg-{parts[1]}-{uuid4().hex[:8]}"
            root = (SANDBOX_ROOT / name).resolve()
            if root.parent != SANDBOX_ROOT.resolve() or (resume and not (root / "sandbox.sqlite3").is_file()):
                await message.answer("Запуск Sandbox отсутствует.")
                return
            with run_lease(root):
                case_id = read_status(root)["case"] if resume else parts[1]
                if case_id not in BY_ID:
                    await message.answer("Этот запуск продолжается только через отдельную процедуру приёмки.")
                    return
                run = self.active_sandbox = SandboxRun(root, BY_ID[case_id])
                if resume:
                    run.agency.resume()
                    run.store.update(mode="sandbox")
                await message.answer(f"Запуск Sandbox {name}. История: /sandbox status {name}.")

                async def notify(progress):
                    try:
                        await message.answer(f"Sandbox {name} · версия {progress['revision']} · {progress['stage']}")
                    except TelegramAPIError as exc:
                        run.store.error("Уведомление Sandbox", type(exc).__name__)

                result = await run.run(on_progress=notify)
            paid = run.store.query("SELECT coalesce(sum(amount_kopecks),0) AS net FROM finance")[0]["net"]
            summary = (f"Sandbox {'остановлен' if result['halted'] else 'завершён'}: {result['stage']}. "
                       f"Бесплатных коннектов в тесте: {result['free_connects']}. Запусков AI: {result['ai_runs']}.")
            buttons = []
            if result["stage"] == "accepted":
                summary += f"\nИтог в тестовом учёте {paid/100:.2f} ₽."
                buttons.append(("Получить результат", f"ops:sandbox_file:{name}"))
            await message.answer(summary, reply_markup=keyboard(buttons))
        finally:
            self.active_sandbox = None
            self.sandbox_running = False

    async def local_record(self, command, args):
        if self.agency.stopped() or self.store.settings()["halted"]:
            return "Обработка остановлена."
        if command == "order_add":
            values = args.split(maxsplit=4)
            if len(values) != 5:
                return "Формат /order_add ID вид имя_файла ГГГГ-ММ-ДД название"
            order_id, kind, source, deadline, title = values
            date.fromisoformat(deadline)
            directory = self.orders.create(order_id, title, {"kind": kind, "source": source, "deadline": deadline})
            return f"Создан заказ {order_id}. Поместите входной файл в {directory / 'input'}."
        if command == "order_run":
            return ("Заказ поставлен в очередь. Результат появится в /orders."
                    if self.agency.enqueue_order(args.strip()) else "Заказ отсутствует или агентство остановлено.")
        order_id, _, value = args.partition(" ")
        if not self.store.query("SELECT id FROM orders WHERE id=?", (order_id,)):
            return "Локальный заказ с таким ID отсутствует."
        if command == "message_add":
            if not value.strip() or len(value) > 3000:
                return "Формат /message_add ID текст (до 3000 символов)."
            self.store.write("INSERT INTO messages(order_id,direction,body,created_at) VALUES(?,?,?,?)",
                             (order_id, "manual", value, now()))
            self.store.event("Добавлено сообщение вручную", order_id)
            return "Запись сохранена в локальной истории."
        from .reusable_tools import kopecks
        parts = value.split()
        if len(parts) not in {2, 3} or parts[0] not in {"income", "commission", "expense"}:
            return "Формат /finance_add ID income|commission|expense сумма_в_рублях [номер_операции]"
        kind, price = parts[:2]
        reference = parts[2] if len(parts) == 3 else None
        if reference and not re.fullmatch(r"[\w.-]{1,80}", reference):
            return "Недопустимый номер операции."
        amount = kopecks(price.replace(",", "."))
        if amount <= 0:
            return "Сумма должна быть больше нуля."
        stored = self.store.record_finance(order_id, kind, amount if kind == "income" else -amount, reference)
        return "Учёт обновлён." if stored else "Операция уже учтена."

    def status(self):
        settings = self.store.settings()
        pending = self.store.query("SELECT count(*) AS n FROM tasks WHERE state='pending'")[0]["n"]
        rows = self.store.query("SELECT status,count(*) AS n FROM orders GROUP BY status")
        summary = ", ".join(f"{row['status']} × {row['n']}" for row in rows) or "нет"
        return f"В очереди {pending}. Заказы по состоянию QA и передачи — {summary}. Режим: {settings['mode']}. Пауза: {'да' if settings['paused'] else 'нет'}. " \
               f"Экстренная остановка: {'да' if settings['halted'] else 'нет'}."

    def change(self, args):
        key, _, value = args.strip().partition(" ")
        if key == "scout_mode" and value in {"initial", "incremental"}:
            self.store.update(scout_mode=value)
            return f"Следующий разрешённый проход · {value.upper()} SCAN."
        if key == "scout_rubrics" and value in {"favorites", "all"}:
            from .scout import SCOUT_RUBRICS

            self.store.update(scout_rubrics=value)
            return f"Рубрики Kwork · {SCOUT_RUBRICS[value]}."
        if key == "scout_categories" and len(value) <= 250:
            categories = list(dict.fromkeys(item.strip().casefold() for item in value.split(",") if item.strip() not in {"", "-"}))
            self.store.update(scout_categories=categories)
            return f"Приоритетные категории · {', '.join(categories) or 'без приоритета'}."
        if key == "cold_start" and value in {"on", "off"}:
            self.store.update(cold_start=value == "on")
            return f"COLD START: {value}. При включении: от 500 ₽, оценка для ранжирования, не больше двух активных заказов."
        if key in BOUNDS and value.isdecimal():
            minimum, maximum = BOUNDS[key]
            if minimum <= int(value) <= maximum:
                self.store.update(**{key: int(value)})
                if key == "max_ai_concurrency":
                    return f"{key} = {value}. Применится при следующем запуске исполнителя."
                return f"{key} = {value}"
        if key in {"allow_topics", "deny_topics", "scout_topics"} and len(value) <= 250:
            topics = [topic.strip() for topic in value.split(",") if topic.strip() and topic.strip() != "-"]
            self.store.update(**{key: topics})
            return f"{key} = {', '.join(topics) or 'все'}"
        return "Укажите допустимый ключ и значение. Пример /set min_budget 1000. Список доступен в /settings."

    def order_status(self, row, tables):
        from .orders import OrderError, read_brief_snapshot
        from .intelligent import fingerprint_of
        query, oid = self.store.query, row["id"]
        task = query("""SELECT id,state,attempts FROM tasks WHERE kind='order'
            AND json_extract(payload,'$.order_id')=? ORDER BY id DESC LIMIT 1""", (oid,))
        current = task[0] if task else {}
        stage = current.get("state", "—")
        owner = f"task#{current['id']}" if stage == "running" else "—"
        if "dag_tasks" in tables:
            active = query("""SELECT role,latest_run FROM dag_tasks WHERE state='running'
                AND instr(workflow,? || '/')=1""", (oid,))
            if active:
                owner = ", ".join(f"{a['role']}#{a['latest_run'][:8]}" for a in active)
        transfer = "—"
        if "external_actions" in tables:
            actions = query("""SELECT state FROM external_actions WHERE kind='delivery'
                AND json_extract(payload,'$.order_id')=? ORDER BY state='unknown' DESC,changed_at DESC LIMIT 1""",(oid,))
            if actions:
                transfer = actions[0]["state"]
        revision, budget, qa = "?", "—", "не подтверждено"
        try:
            home = self.orders.workspace(oid)
            _, spec, hashes = read_brief_snapshot(self.orders.confined(home/"task.md",home),
                                                  self.orders.confined(home/"requirements.json",home))
            revision = fingerprint_of(hashes)
            limits = spec.get("execution_budget") or {}
            calls = query("SELECT count(*) n FROM order_spend WHERE order_id=? AND revision=?",
                          (oid,revision))[0]["n"] if "order_spend" in tables else "?"
            budget = f"{calls}/{limits.get('calls','—')} выз. · {limits.get('tokens','—')} ток."
            if stage != "running":
                qa = self.orders.verified_delivery(oid).checksum[:12]
        except (OrderError, OSError, ValueError, AttributeError, TypeError):
            pass
        last = query("SELECT digest FROM checked_versions WHERE order_id=? AND expires>? ORDER BY id DESC LIMIT 1",
                     (oid,now())) if "checked_versions" in tables else []
        step = ("сверить историю без повтора" if transfer in {"unknown","executing"} else
                "наблюдать" if stage == "running" else "проверить полномочия и ревизию" if qa != "не подтверждено"
                else "проверить вход и QA")
        due = row["deadline"] or "—"
        if not re.fullmatch(r"[0-9T:Z +.\-]+",due):
            due = "—"
        return (f"{oid} · rev {revision[:10]} · {row['status']} · {stage} ×{current.get('attempts',0)} · {owner}\n"
                f"Срок {due} · бюджет {budget}\nQA {qa} · архив {last[0]['digest'][:12] if last else '—'}"
                f" · передача {transfer} · {step}")

    def panel(self, command, args=""):
        store = self.store
        if args and command in {"agents", "tasks", "orders", "usage"}:
            from .telegram_views import SandboxView

            store = SandboxView(args.strip())
        query = store.query
        if command == "report":
            days = int(args) if args in {"1", "7", "30"} else 7
            date_from = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            totals = query("""SELECT (SELECT count(*) FROM projects WHERE first_seen>=?) AS projects,
                (SELECT count(*) FROM offers WHERE status='sent' AND changed_at>=?) AS sent,
                (SELECT count(*) FROM task_results WHERE created_at>=?) AS task_results,
                (SELECT coalesce(sum(amount_kopecks),0) FROM finance WHERE created_at>=?) AS profit""", (date_from,)*4)[0]
            return (f"Отчёт за {days} дн.\nНовых проектов · {totals['projects']}\nПодтверждённых откликов · {totals['sent']}"
                    f"\nРезультатов задач · {totals['task_results']}\nФинансовый итог по журналу · {totals['profit']/100:.2f} ₽")
        if command == "dashboard":
            counts = query("""SELECT (SELECT count(*) FROM projects) AS projects,
                (SELECT count(*) FROM offers WHERE status='sent') AS sent,
                (SELECT count(*) FROM tasks WHERE state='pending') AS tasks,
                (SELECT count(*) FROM offers WHERE status='unknown') AS uncertain,
                (SELECT count(*) FROM orders) AS orders,
                (SELECT count(*) FROM tasks WHERE state='running') AS running""")[0]
            return (self.status() + f"\nПроекты: {counts['projects']}. Отклики: {counts['sent']}. "
                    f"Заказы: {counts['orders']}. В очереди: {counts['tasks']}. Выполняются: {counts['running']}. "
                    f"Ожидают сверки: {counts['uncertain']}.")
        if command == "projects":
            from .portfolio_catalog import priority_rank

            sort = "budget_max DESC,last_seen DESC" if args == "budget" else "published_at IS NULL,published_at DESC,first_seen DESC,id DESC"
            priorities = store.settings()["scout_categories"] if not args else []
            rows = query(f"SELECT * FROM scout_catalog ORDER BY {sort} LIMIT ?", (80 if priorities else 12,))
            if priorities:
                rows.sort(key=lambda row: priority_rank(row, priorities))
            return lines(rows[:12],
                         lambda row: f"{row['id']} · {row['title']} · {row['budget_min'] or '?'} ₽\n"
                         f"{row['scout_status']} · {row['category'] or 'категория не указана'} · "
                         f"{row['published_at'][:10] if row['published_at'] else 'публикация не указана'}\n{row['url']}")
        if command == "scout":
            from .scout import ScanReport

            rows = query("SELECT report FROM scout_runs ORDER BY started_at DESC LIMIT 1")
            if not rows:
                return "Подробный отчёт появится после следующего разрешённого прохода Scout."
            report = ScanReport(**json.loads(rows[0]["report"]))
            if self.agency.stopped() or store.settings()["paused"]:
                report.next_scan = None
            return report.text()
        if command == "scout_settings":
            from .portfolio_catalog import DIRECTIONS

            from .scout import SCOUT_RECHECK_MINUTES, SCOUT_RUBRICS

            settings = store.settings()
            priorities = ", ".join(DIRECTIONS.get(key, key) for key in settings["scout_categories"]) or "без приоритета"
            rubrics = SCOUT_RUBRICS[settings["scout_rubrics"]]
            return (f"Следующий разрешённый проход · {settings['scout_mode'].upper()} SCAN\nГлубина · {settings['scout_depth']} стр.\n"
                    f"Интервал · {settings['scan_minutes']} мин.\nПриоритет · {priorities}\n"
                    f"Рубрики Kwork · {rubrics}\n"
                    "INITIAL · все предложения. INCREMENTAL · новые и периодическая сверка всех.\n"
                    f"Сверка всех · при первом проходе и затем через {SCOUT_RECHECK_MINUTES} мин. на очередном цикле.\n"
                    "Настройки сохраняются. Для запуска требуется отдельный разрешённый контур.")
        if command == "scout_history":
            rows = query("""SELECT h.project_id,h.created_at,h.reason,p.title FROM scout_history h LEFT JOIN projects p
                ON p.platform=h.platform AND p.id=h.project_id WHERE h.state IN ('rejected','declined') ORDER BY h.seq DESC LIMIT 15""")
            return lines(rows, lambda row: f"{row['project_id']} · {row['title'] or '—'}\n{row['reason'] or 'Решение владельца'} · {row['created_at'][:10]}",
                         "История отказов пока пуста.")
        if command == "offers":
            return lines(query("SELECT * FROM offers WHERE status='sent' ORDER BY changed_at DESC LIMIT 12"),
                         lambda r: f"{r['project_id']} · {r['status']} · {r['price']} ₽ · {r['days']} дн.\n{r['title']}")
        if command == "orders" and store is self.store:
            from .assessment import resources
            quota = resources(self.agency)["headroom_pct"].get("primary")
            tables = {r["name"] for r in query("SELECT name FROM sqlite_master WHERE type='table'")}
            rows = query("""SELECT id,status,deadline FROM orders
                WHERE status NOT IN ('closed','delivered','accepted','cancelled','canceled')
                ORDER BY updated_at DESC LIMIT 10""")
            head = self.status() + (" STOP." if self.agency.stopped() else "")
            head += " Квота " + (f"{quota}%" if quota is not None else "неизвестна")
            return (head + "\n" + lines(rows, lambda r:self.order_status(r,tables),"Локальных заказов нет."))[:3700]
        if command == "orders":
            result = lines(query("SELECT * FROM orders WHERE status NOT IN ('closed','delivered','accepted','cancelled','canceled') "
                                 "ORDER BY updated_at DESC LIMIT 10"),
                           lambda r: f"{r['id']} · {r['status']} · {r['title']}", "Локальных заказов нет.")
            if query("SELECT 1 FROM sqlite_master WHERE name='market_records'"):
                rows = query("SELECT remote_id,title,status FROM market_records WHERE kind='order' ORDER BY changed_at DESC LIMIT 10")
                if rows:
                    result += "\n\nСнимок Kwork\n" + lines(rows, lambda r: f"{r['remote_id']} · {r['status'] or 'статус неизвестен'} · {r['title']}")
            return result[:3700]
        if command == "tasks":
            rows = query("SELECT id,kind,task_key,state,attempts FROM tasks ORDER BY state='running' DESC,state='pending' DESC,id DESC LIMIT 12")
            detail = lines(rows, lambda r: f"#{r['id']} · {r['kind']} · {r['state']} · попыток {r['attempts']} · {r['task_key'][:90]}",
                           "Задач в очереди нет.")
            if query("SELECT 1 FROM sqlite_master WHERE name='dag_tasks'"):
                dag = query("SELECT workflow,node,role,state FROM dag_tasks ORDER BY state='running' DESC,state='queued' DESC,rowid DESC LIMIT 12")
                if dag:
                    detail += "\n\nПодзадачи DAG\n" + lines(dag, lambda r: f"{r['role']} · {r['state']} · {r['workflow']} / {r['node']}")
            return detail[:3700]
        if command == "messages":
            current = args.strip()
            selected = (query("SELECT * FROM messages WHERE order_id=? ORDER BY id DESC LIMIT 8", (current,)) if current else
                        query("SELECT * FROM messages ORDER BY id DESC LIMIT 8"))
            result = lines(selected,
                         lambda r: f"{r['order_id'] or '—'} · {r['direction']} · {r['body'][:230]}",
                         "Локальных сообщений нет.")
            if not current and query("SELECT 1 FROM sqlite_master WHERE name='market_previews'"):
                previews = query("SELECT title,body FROM market_previews ORDER BY observed_at DESC LIMIT 8")
                if previews:
                    result += "\n\nПревью входящих\n" + lines(previews, lambda r: f"{r['title']} · {r['body'][:190]}")
            return result[:3700]
        if command == "agents":
            if query("SELECT 1 FROM sqlite_master WHERE name='agent_registry'"):
                from .dag import RuntimeJournal

                active = RuntimeJournal.read_agents(store)
                paused = ({r["name"] for r in query("SELECT name FROM operator_controls WHERE scope='role' AND paused=1")}
                          if query("SELECT 1 FROM sqlite_master WHERE name='operator_controls'") else set())
                return lines(active, lambda r: f"{r['role']} · {r['model']} · {r['state']}"
                             + (" · новые задачи на паузе" if r["role"] in paused else "")
                             + (f"\n{r['workflow']} / {r['node']} · {r['started_at']} · {r['elapsed_seconds']} с" if r['node'] else ""))
            rows = query("SELECT name,status,updated_at FROM agents ORDER BY updated_at DESC LIMIT 15")
            return lines(rows, lambda r: f"{r['name']} · {r['status']}", "Специалисты ещё не выполняли задачи.")
        if command == "finance":
            if not store.simulation:
                expected = query("""SELECT coalesce(sum(expected_kopecks),0) AS total,
                    coalesce(sum(payment_state='unpaid'),0) AS unpaid,coalesce(sum(payment_state='unknown'),0) AS unknown
                    FROM market_expectations""")[0]
                partial = query("SELECT count(*) AS n FROM market_settlements WHERE state='partial'")[0]["n"]
                ledger = {row["kind"]: row["total"] for row in query(
                    "SELECT kind,sum(amount_kopecks) AS total FROM market_finance GROUP BY kind")}
                income, commission, refunds, expenses = (ledger.get(key, 0) for key in ("income", "commission", "refund", "expense"))
                report = (f"Сверка площадки · ожидается {expected['total']/100:.2f} ₽\n"
                          f"Доход {income/100:.2f} ₽ · комиссия {commission/100:.2f} ₽\n"
                          f"Возвраты {refunds/100:.2f} ₽ · расходы {expenses/100:.2f} ₽\n"
                          f"Подтверждённый итог {(income-commission-refunds-expenses)/100:.2f} ₽\n"
                          f"Неоплаченных {expected['unpaid']} · неизвестно {max(0, expected['unknown'] - partial)} · частично {partial}")
            else:
                report = "Виртуальный учёт Sandbox"
            rows = query("SELECT kind,sum(amount_kopecks) AS total FROM finance GROUP BY kind")
            total = sum(row["total"] for row in rows)
            return (report + "\n\n" + lines(rows, lambda r: f"{r['kind']} · {r['total']/100:.2f} ₽",
                          "Записей отдельного учёта нет.") + f"\nИтог отдельного учёта: {total/100:.2f} ₽.")
        if command == "usage":
            trace = query("SELECT 1 FROM sqlite_master WHERE name='codex_runs'")
            rows = query("""SELECT model,count(*) AS n, sum((julianday(coalesce(ended_at,'now'))-julianday(started_at))*86400) AS seconds,
                sum(json_extract(usage,'$.input_tokens')) AS input,sum(json_extract(usage,'$.output_tokens')) AS output,
                sum(json_extract(usage,'$.cached_input_tokens')) AS cached FROM codex_runs WHERE started_at>=? GROUP BY model""",
                         (day_start(),)) if trace else []
            if not rows:
                rows = query("""SELECT model,count(*) AS n,sum(seconds) AS seconds,sum(input_tokens) AS input,
                    sum(output_tokens) AS output,sum(cached_input_tokens) AS cached FROM usage WHERE created_at>=? GROUP BY model""", (day_start(),))
            usage = lines(rows, lambda r: f"{r['model']} · {r['n']} запусков · {r['seconds'] or 0:.1f} с · "
                          f"токены {r['input'] or 0}/{r['output'] or 0} · кеш {r['cached'] or 0}",
                          "Сегодня обращений к Codex не было.")
            settings = store.settings()
            usage += f"\nОдновременных процессов (настройка): {settings.get('max_ai_concurrency', 3)}."
            paused = settings["ai_paused_until"]
            if paused and paused > now():
                reset = datetime.fromisoformat(paused).astimezone(timezone(timedelta(hours=3)))
                return f"{usage}\nСледующая проверка лимита {reset:%d.%m %H:%M} МСК."
            return usage + "\nТочного остатка лимита ChatGPT Plus нет."
        if command == "settings":
            settings = self.store.settings()
            return "\n".join(f"{key} = {settings[key]}" for key in [*BOUNDS, "allow_topics", "deny_topics", "scout_topics", "cold_start"]) + "\nРасходы: 0 ₽."
        if command == "logs":
            return lines(query("SELECT * FROM events ORDER BY id DESC LIMIT 14"), lambda r: f"{r['label']} · {r['info']}")
        return ("/start · /dashboard · /projects · /offers · /orders · /messages · /agents · /finance · "
                "/usage · /settings · /report · /logs · /auto · /manual · /semi · /pause · /resume · /stop · "
                "/scan · /reconcile · /set · /file ID · /order_add · /order_run · /message_add · /finance_add · "
                "/sandbox · /offer_review · /offer_decide · /tasks · /approvals · /request_action")

    async def notifications(self):
        async with self.notification_lock:
            await self._notifications()

    async def _notifications(self):
        # Confirmed sales receipts are more urgent than general operational logs.
        # Keep their delivery state separate from the sequential journal cursor.
        with self.store.connection(immediate=True) as db:
            settings = self.store._settings(db)
            cursor = settings["telegram_event_cursor"]
            if cursor is None:
                cursor = db.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
                db.execute("UPDATE settings SET value=? WHERE key='telegram_event_cursor'", (json.dumps(cursor),))
            receipts = db.execute("""SELECT e.* FROM events e LEFT JOIN telegram_deliveries d ON d.event_id=e.id
                WHERE e.label=? AND (d.state IS NULL OR d.state!='delivered')
                ORDER BY e.id LIMIT 12""", (RECEIPT_LABEL,)).fetchall()
            rows = db.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT 12", (cursor,)).fetchall()
        if self.last_receipt_failure is None or time.monotonic() - self.last_receipt_failure >= 60:
            for row in receipts:
                if not await self._deliver_notification(row):
                    self.last_receipt_failure = time.monotonic()
                    return
                self.last_receipt_failure = None
        if self.last_notice is not None and time.monotonic() - self.last_notice < settings["notify_minutes"] * 60:
            return
        for row in rows:
            if row["label"] == RECEIPT_LABEL:
                if not self.store.query("SELECT 1 FROM telegram_deliveries WHERE event_id=? AND state='delivered'", (row["id"],)):
                    return
            elif not await self._deliver_notification(row):
                self.last_notice = time.monotonic()
                return
            self.store.write("UPDATE settings SET value=? WHERE key='telegram_event_cursor'", (json.dumps(row["id"]),))
            self.last_event = row["id"]

    async def _deliver_notification(self, row):
        with self.store.connection(immediate=True) as db:
            delivered = db.execute("SELECT state FROM telegram_deliveries WHERE event_id=?", (row["id"],)).fetchone()
            if delivered and delivered["state"] == "delivered":
                return True
            db.execute("""INSERT INTO telegram_deliveries VALUES(?,'pending',1,?,'')
                    ON CONFLICT(event_id) DO UPDATE SET state='pending', attempts=attempts+1,updated_at=excluded.updated_at""",
                       (row["id"], now()))
        try:
            # The dedicated confirmed receipt replaces the redundant generic sales log.
            duplicate = row["label"] == "Состояние отклика" and re.match(r"kwork/\d+: sent\.", row["info"])
            if row["label"] not in {"Поиск проектов", "Telegram: владелец подтверждён",
                                    "Telegram: команда владельца выполнена"} and not duplicate:
                markup = self.notification_keyboard(row)
                await self.bot.send_message(self.owner, self.notification_text(row), **(
                    {"reply_markup": markup} if markup else {}))
                if row["label"] != RECEIPT_LABEL:
                    self.last_notice = time.monotonic()
        except (TelegramAPIError, OSError, asyncio.TimeoutError) as exc:
            self.store.write("""UPDATE telegram_deliveries SET state='pending',error=?,updated_at=?
                              WHERE event_id=?""", (type(exc).__name__, now(), row["id"]))
            return False
        self.store.write("UPDATE telegram_deliveries SET state='delivered',updated_at=?,error='' WHERE event_id=?",
                         (now(), row["id"]))
        return True

    @staticmethod
    def notification_keyboard(row):
        if row["label"] != RECEIPT_LABEL:
            return None
        try:
            key = str(json.loads(row["info"])["id"])
        except (ValueError, TypeError, KeyError):
            return None
        if not re.fullmatch(r"\d{1,20}", key):
            return None
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Посмотреть отклик", url=f"https://kwork.ru/projects/{key}/view")],
            [InlineKeyboardButton(text="Посмотреть отправленный текст", callback_data=f"ops:sent_text:{key}")],
        ])

    @staticmethod
    def notification_text(row):
        from .privacy import mask

        label = row["label"]
        if label in {"Найден кандидат Kwork", "Отправка Kwork подтверждена"}:
            try:
                payload = json.loads(row["info"])
                val = lambda key: "unknown" if payload.get(key) is None else mask(str(payload[key]))
                if label == "Найден кандидат Kwork":
                    return (f"Найден кандидат (требуется оценка)\n{val('title')}\n{val('url')}\n"
                            f"Бюджет: {val('budget')} ₽ · осталось: {val('remaining')}\n"
                            f"Предложений: {val('proposals')} · стоимость отклика: {val('connect_cost')}")
                title = val("project_title" if payload.get("project_title") else "title")
                debit = (f"−{val('observed_debit')}" if payload.get("observed_debit") is not None
                         else f"−{val('booked')} (учёт)" if payload.get("booked") is not None else "неизвестно")
                balance = f" · остаток по учёту: {val('wallet_remaining')}" if payload.get("wallet_remaining") is not None else ""
                return (f"✅ Отклик отправлен · №{val('id')}\n{title[:180]}\n"
                        f"{val('price')} ₽ · срок: {val('days')} дн.\nКоннекты: {debit}{balance}")
            except (ValueError, TypeError, KeyError):
                return f"{label}: данные уведомления требуют проверки."
        return f"{mask(label)} · {mask(row['info'])[:240]}"

    async def notification_loop(self):
        import asyncio

        while True:
            await self.notifications()
            await asyncio.sleep(15)

    async def run(self):
        try:
            await self.bot.get_me()
            if self.operator_only:
                await self.bot.send_message(self.owner, "Kwork AI Agency · меню управления", reply_markup=self.quick_keyboard())
                print("Telegram operator polling ready; menu delivered", flush=True)
            elif self.sandbox_only:
                await self.bot.send_message(self.owner, "Sandbox готов. Используйте /sandbox list.")
            else:
                await self.bot.send_message(self.owner, "Kwork AI Agency готово.", reply_markup=self.quick_keyboard())
            import asyncio
            notices = asyncio.create_task(self.notification_loop()) if not self.sandbox_only else None
            try:
                await self.dispatcher.start_polling(self.bot, handle_signals=False, close_bot_session=False,
                                                    allowed_updates=self.dispatcher.resolve_used_update_types())
            finally:
                if notices:
                    notices.cancel()
                    await asyncio.gather(notices, return_exceptions=True)
        finally:
            if self.live:
                await self.live.wait_closed()
            await self.bot.session.close()
