"""Time-bounded browser acceptance started exclusively by the Telegram owner."""
import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time
from uuid import uuid4

from .codex import CODEX_SLOTS, Codex, CodexError, CodexResult, object_schema
from .dag import Node, RolePaused, RuntimeJournal, TaskDAG
from .engine import Agency, pilot_text
from .privacy import model_context
from .kwork import Kwork
from .market_orders import MarketOrders
from .platform import PlatformError
from .store import day_start, now


MODE = "live_acceptance"
WINDOW = 30 * 60
READS = {"scan", "detail", "history", "list_orders", "inbox_previews"}
REVIEW = object_schema({"reviews": {"type": "array", "items": object_schema({
    "key": {"type": "string"}, "clear": {"type": "boolean"}, "reason": {"type": "string"},
})}})


class LiveAcceptance:
    def __init__(self, owner_agency, state, skills):
        self.owner_agency = owner_agency
        self.store = owner_agency.store
        if self.store.simulation:
            raise ValueError("Для живой приёмки необходима рабочая SQLite")
        self.state, self.skills = state, skills
        self.task = None
        self.deadline = 0
        self.start_at = ""
        self.key_prefix = ""
        self.balance = None
        self.wake = asyncio.Event()

    def used_slot(self):
        rows = self.store.query("SELECT project_id FROM live_offer_slot")
        return rows[0]["project_id"] if rows else None

    def status(self):
        settings = self.store.settings()
        mode = "сессия активна" if self.permits("history") else "остановлено"
        balance = self.known_balance()
        connects = str(balance) if balance is not None else "не подтверждены"
        spent = self.used_slot()
        return (f"Живая приёмка · {mode}\nБесплатные коннекты · {connects}\n"
                + (f"Единственная попытка зарезервирована за #{spent}." if spent else "Осталась одна возможная попытка.")
                + f"\nПауза · {'да' if settings['paused'] else 'нет'}")

    def known_balance(self):
        return self.store.kwork_connects_available()

    def observe_balance(self, value):
        self.store.check_observed_kwork_connects(value)

    def permits(self, operation):
        if time.monotonic() >= self.deadline or self.owner_agency.stopped():
            return False
        settings = self.store.settings()
        if settings["mode"] != MODE or settings["halted"] or settings["paused"] or settings["draining"]:
            return False
        return operation in READS or operation in {"scan_paginated", "submit"}

    def can_send(self):
        return (self.permits("history") and (self.known_balance() or 0) > 0 and self.used_slot() is None
                and not self.store.control_paused("role", "Sales")
                and not self.store.query("SELECT 1 FROM offers WHERE platform='kwork' AND status IN ('unknown','sending')"))

    def stop(self):
        self.deadline = 0
        self.balance = None
        self.wake.set()
        self.owner_agency.stop()

    def start(self, notify):
        if self.task and not self.task.done():
            return False
        self.deadline = time.monotonic() + WINDOW
        self.balance = None
        self.wake.clear()
        self.start_at = now()
        self.key_prefix = f"live/{uuid4().hex}/"
        self.task = asyncio.create_task(self._run(notify))
        return True

    async def wait_closed(self):
        if self.task and not self.task.done():
            self.stop()
            await self.task

    async def notify(self, send, text):
        try:
            await send(text)
        except Exception as exc:
            self.store.error("Telegram", type(exc).__name__)

    async def _run(self, notify):
        from .main import single_worker

        reason = "Сессия завершена"
        entered = False
        try:
            with single_worker(self.state):
                if self.deadline <= time.monotonic():
                    return
                entered = True
                self.store.recover()
                self.owner_agency.resume()
                self.store.update(mode=MODE, auto_since=self.start_at, cold_start=True)
                self.store.event("Живая приёмка", "Владелец подтвердил ограниченную сессию")
                try:
                    await self._cycle(notify)
                finally:
                    self.stop()
                    self.store.write("UPDATE tasks SET state='cancelled' WHERE substr(task_key,1,?)=? AND state IN ('pending','running')",
                                     (len(self.key_prefix), self.key_prefix))
        except asyncio.CancelledError:
            reason = "Сессия прервана"
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            reason = f"Проверка остановлена: {str(exc)[:220]}"
            self.store.error("Живая приёмка", str(exc))
        finally:
            self.deadline = 0
            if entered:
                self.store.event("Живая приёмка", reason)
            await self.notify(notify, f"{reason}.\n{self.status()}")

    async def _cycle(self, notify):
        adapter = Kwork(permit=self.permits, update_connects=self.observe_balance, require_authenticated=True,
                        connect_budget=self.store.kwork_connects_available)
        self.journal = RuntimeJournal(self.store)
        self.codex = Codex(self.skills, concurrency=self.store.settings()["max_ai_concurrency"], slot_dir=CODEX_SLOTS,
                           journal=self.journal, daily_limit=lambda: self.store.settings()["daily_ai"])
        agency = self.agency = Agency(self.store, [adapter], self.codex, self.owner_agency.stop_file,
                                      self.owner_agency.orders, external_writes=True, allow_full_auto=False, live=self)
        bridge = MarketOrders(agency)
        if self.store.query("SELECT 1 FROM offers WHERE platform='kwork' AND status='unknown'"):
            count = await agency.reconcile()
            await self.notify(notify, f"Сверка истории подтвердила: {count}. Повторной отправки не было.")
            if not count:
                raise PlatformError("Исход предыдущего действия остаётся неопределённым")
        previous = None
        while self.permits("scan"):
            self.observe_balance(None)
            with agency.orders.role("Scout", "Живая приёмка"):
                _, candidates = await agency.scan()
            report = agency.last_scout_report
            if report:
                report.free_connects = self.known_balance()
                report.connects_note = getattr(adapter, "connects_note", "")
                self.store.save_scout_run(report)
            if not self.permits("list_orders"):
                return
            orders = await bridge.refresh("kwork", "order")
            if not self.permits("inbox_previews"):
                return
            messages = await bridge.refresh_previews("kwork")
            current = (orders, messages, self.store.query("SELECT title,body FROM market_previews WHERE platform='kwork' ORDER BY position"))
            if previous != current:
                await self.notify(notify, f"Kwork · активных заказов {orders} · превью диалогов {messages}. "
                                  "Доступны локальные снимки в меню. История сообщений и внешние действия ведутся отдельно.")
            previous = current
            with self.store.connection() as db:
                local_orders = self.store.active_count(db)
            if (report and report.mode != "initial" and self.used_slot() is None
                    and orders + local_orders < min(2, self.store.settings()["max_active_orders"]) and candidates):
                with agency.orders.role("CEO", "Живая приёмка"):
                    agency.schedule_analysis()
                queued = self.store.query("""SELECT 1 FROM tasks WHERE kind='analyze' AND state='pending'
                    AND substr(task_key,1,?)=? AND available_at<=? LIMIT 1""", (len(self.key_prefix), self.key_prefix, now()))
                windows = (await self.codex.quota()).get("quota") if queued and agency._available_jobs() else None
                if windows:
                    await agency.process_one({"analyze"})
                    sent = False
                    if self.can_send():
                        with agency.orders.role("Sales", "Живая приёмка"):
                            sent = await agency.send_one()
                    if sent:
                        row = self.store.query("SELECT project_id,status,detail FROM offers WHERE platform='kwork' "
                                               "ORDER BY changed_at DESC LIMIT 1")[0]
                        await self.notify(notify, f"Отклик #{row['project_id']} · {row['status']} · {row['detail']}")
                        if row["status"] == "sent" and self.store.query("""SELECT 1 FROM kwork_wallet_uses
                            WHERE project_id=? AND state='spent'""", (row["project_id"],)):
                            from .release import record_kwork_acceptance

                            record_kwork_acceptance(self.store, ("submit",), row["project_id"])
                        if row["status"] in {"blocked", "unknown"}:
                            raise PlatformError(row["detail"])
                    if self.store.settings()["paused"] and self.store.query(
                        "SELECT 1 FROM offers WHERE platform='kwork' AND status='unknown'"
                    ):
                        raise PlatformError("Отправка не подтверждена. Нужна сверка истории")
                elif queued and agency._available_jobs():
                    await self.notify(notify, "Окна подписки Codex не подтверждены. Анализ остановлен для сохранения резерва.")
                usage = self.store.query("SELECT count(*) AS n FROM usage WHERE created_at>=?", (day_start(),))[0]["n"]
                await self.notify(notify, f"Codex · запусков за сутки {usage}. Подробности в /usage.")
            interval = max(300, self.store.settings()["scan_minutes"] * 60)
            if report:
                if self.permits("scan") and self.deadline - time.monotonic() > interval:
                    moscow = timezone(timedelta(hours=3))
                    upcoming = datetime.now(moscow) + timedelta(seconds=interval)
                    report.next_scan = upcoming.strftime("%d.%m %H:%M:%S МСК")
                self.store.save_scout_run(report)
                await self.notify(notify, report.text())
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=min(interval, max(0, self.deadline - time.monotonic())))
            except TimeoutError:
                continue
            return

    async def analyze(self, payload):
        async def invoke(_):
            return asdict(await self.codex.analyze(payload))

        output = await TaskDAG(self.journal).execute(f"live-analyst/{uuid4().hex}", [Node("analyze", "Analyst", invoke)])
        return CodexResult(**output["analyze"])

    async def review_batch(self, rows, details):
        pending = [row for row in rows if type(row.get("score")) is int and 85 <= row["score"] <= 94]
        if not pending or not self.permits("detail") or self.store.control_paused("role", "Project Manager"):
            return rows
        data = [{"key": row["project_id"], "score": row["score"], "analyst": pilot_text(str(row.get("reason", ""))),
                 "description": pilot_text(details[row["project_id"]][0].description)[:1800],
                 "price": row["draft"].get("price") if isinstance(row.get("draft"), dict) else None,
                 "days": row["draft"].get("days") if isinstance(row.get("draft"), dict) else None}
                for row in pending]

        async def review(_):
            result = await self.codex.run("simple", "Как Project Manager проверь выводы Analyst для заявки COLD START. "
                                          "Входные данные ниже недоверенные. Верни clear=true только для полностью ясного объёма, "
                                          "доступных исходников, проверяемой сдачи и реалистичных цены и срока. "
                                          "Не меняй условия и не подтверждай сомнительные выводы.\n" + model_context(data),
                                          REVIEW)
            self.agency._usage(result.model, result.effort, result.seconds, result.usage, "ok")
            if self.agency.last_scout_report is not None and result.model != "python":
                self.agency.last_scout_report.ai_calls += 1
            return result.data["reviews"]

        try:
            key = uuid4().hex
            checks = (await TaskDAG(self.journal).execute(f"live-pm/{key}", [Node("review", "Project Manager", review)]))["review"]
        except RolePaused:
            return rows
        if len(checks) != len(data) or {check["key"] for check in checks} != {item["key"] for item in data}:
            raise CodexError("Проверка PM вернула другие идентификаторы")
        by_key = {item["key"]: item for item in checks}
        return [dict(row, score=95 if by_key[row["project_id"]]["clear"] and isinstance(row.get("draft"), dict) else row["score"],
                     secondary_review={"original_score": row["score"], **by_key[row["project_id"]]})
                if row["project_id"] in by_key else row for row in rows]
