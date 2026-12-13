"""Local marketplace transport and deterministic customer. No Kwork transport is loaded."""
import argparse
from collections import ChainMap
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3

from .codex import CODEX_SLOTS, Codex, CodexLimitError, CodexResult, official_limit
from .engine import Agency
from .orders import OrderError, OrderExecutor, digest
from .platform import PlatformError, Project, ProjectPage, Submission
from .scout import published_at
from .sandbox_commercial import OFFERS, TERMS, IMAGE, materials, order_id as revision_id
from .sandbox_cases import BY_ID, CASES, build_input, requirements
from .sandbox_trials import ATTACHMENTS, TRIALS, requirements as trial_requirements
from .store import Store, now

TRIALS = ChainMap(OFFERS, TRIALS)

ROOT = Path(__file__).resolve().parents[1]
SANDBOX_ROOT = ROOT / "state" / "sandbox"
TERMINAL = {"accepted", "offer_rejected", "source_unavailable", "needs_review",
            "expired", "customer_rejected", "analysis_blocked"}
TIMELINE = TERMINAL | {"published", "analyzing", "proposal_received", "awarded", "queued", "clarified",
                       "qa_passed", "qa_blocked", "quota_pause", "worker_restarted", "revision_requested", "waiting_quota",
                       "offer_uncertain"}
LOCAL_RESERVE_REASONS = {"Достигнут внутренний резерв подписки", "Достигнут резерв подписки или предел Codex"}

TABLES = """
CREATE TABLE IF NOT EXISTS sandbox_session (
 id INTEGER PRIMARY KEY CHECK(id=1), case_id TEXT NOT NULL, stage TEXT NOT NULL,
 revision INTEGER NOT NULL, ai INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_receipts (
 project_id TEXT PRIMARY KEY, proposal TEXT NOT NULL, decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_deliveries (
 revision INTEGER PRIMARY KEY, name TEXT NOT NULL, digest TEXT NOT NULL, verdict TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_wallet (
 id INTEGER PRIMARY KEY CHECK(id=1), free_connects INTEGER NOT NULL CHECK(free_connects>=0)
);
CREATE TABLE IF NOT EXISTS sandbox_dialog (
 event_key TEXT PRIMARY KEY, message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id)
);
CREATE TABLE IF NOT EXISTS sandbox_agreements (
 revision INTEGER PRIMARY KEY, inbound_id INTEGER NOT NULL, outcome TEXT NOT NULL, price_rubles INTEGER NOT NULL, days INTEGER NOT NULL
);
"""


class SandboxMarketplace:
    name = "sandbox"

    def __init__(self, store, case, root, *, listings=(), page_size=10):
        if not store.simulation:
            raise PlatformError("Sandbox требует отдельную тестовую SQLite")
        self.store, self.case, self.root = store, case, root
        self.listings, self.page_size = tuple(listings), max(1, page_size)
        with store.connection() as db:
            db.executescript(TABLES)
            db.execute("INSERT OR IGNORE INTO sandbox_wallet SELECT 1,3-count(*) FROM sandbox_receipts")

    def change(self, stage, message="", revision=None):
        with self.store.connection(immediate=True) as db:
            if revision is None:
                db.execute("UPDATE sandbox_session SET stage=? WHERE id=1", (stage,))
            else:
                db.execute("UPDATE sandbox_session SET stage=?,revision=? WHERE id=1", (stage, revision))
            db.execute("INSERT INTO events(label,info,created_at) VALUES (?,?,?)", (stage, message[:300], now()))

    def state(self):
        return self.store.query("SELECT * FROM sandbox_session WHERE id=1")[0]

    async def scan(self):
        case = self.case
        if self.state()["stage"] not in {"published", "analyzing"}:
            return []
        incomplete = case.scenario == "incomplete" and not self.store.query(
            "SELECT 1 FROM events WHERE label='clarified' LIMIT 1"
        )
        brief = case.brief
        if incomplete:
            brief = "Требуется уточнение объёма. Покупатель предоставит данные позже."
        else:
            data = "Стартовая публичная страница предоставлена" if case.id == "26" else "Входной файл предоставлен заказчиком"
            brief += f" Направление: {case.category}. {data}. Нужен один проверяемый итоговый файл."
        event = self.store.query("SELECT created_at FROM events WHERE label='published' ORDER BY id LIMIT 1")
        budget, days = TERMS[case.id][:2] if case.id in TERMS else (1800, 2)
        if case.id in TERMS:
            brief += f" Бюджет до {budget} руб., срок до {days} дн."
        return [Project(self.name, case.id, f"https://sandbox.invalid/projects/{case.id}", case.title,
                        brief, 500, budget, f"{days} дн." if case.id in TERMS else "2 дня", event[0]["created_at"] if event else None, case.category), *self.listings]

    async def scout_cursor_revision(self):
        rows = await self.scan()
        return json.dumps([(p.id, p.published_at) for p in rows], sort_keys=True)

    async def scan_page(self, cursor, *, order):
        if order != "published_desc" or (cursor is not None and not cursor.isdecimal()):
            raise PlatformError("Неизвестная сортировка или страница Sandbox")
        start = int(cursor or 0)
        projects = sorted(await self.scan(), key=lambda project: published_at(project.published_at) or "", reverse=True)
        end = start + self.page_size
        return ProjectPage(tuple(projects[start:end]), str(end) if end < len(projects) else None, order=order)

    async def detail(self, project_id):
        projects = await self.scan()
        for project in projects:
            if project.id == project_id:
                return project
        raise PlatformError("Тестовая карточка недоступна")

    async def submit(self, proposal, before_click):
        if proposal.project_id != self.case.id:
            raise PlatformError("Тестовый заказчик не подтверждён для этого проекта")
        if await self.reconcile(proposal.project_id):
            return Submission("sent", "Тестовый отклик уже получен")
        if not self.free_connects():
            raise PermissionError("Нет бесплатных коннектов")
        before_click()
        with self.store.connection(immediate=True) as db:
            db.execute("INSERT INTO sandbox_receipts VALUES(?,?,?)",
                       (proposal.project_id, json.dumps({"body": proposal.body, "days": proposal.days, "price": proposal.price},
                                                       ensure_ascii=False), "pending"))
            if not db.execute("UPDATE sandbox_wallet SET free_connects=free_connects-1 WHERE id=1 AND free_connects>0").rowcount:
                raise PlatformError("Пробный баланс изменился, требуется сверка")
        self.change("proposal_received", "Виртуальный заказчик получил отклик")
        return Submission("sent", "Тестовый отклик подтверждён локальным журналом биржи")

    def free_connects(self):
        return self.store.query("SELECT free_connects FROM sandbox_wallet WHERE id=1")[0]["free_connects"]

    async def reconcile(self, project_id):
        return bool(self.store.query("SELECT 1 FROM sandbox_receipts WHERE project_id=?", (project_id,)))

    def message(self, text, direction="inbound"):
        self.store.write("INSERT INTO messages(order_id,direction,body,created_at) VALUES(?,?,?,?)",
                         (self.case.id, direction, text, now()))

    def exchange_message(self, db, key, body, direction="inbound"):
        if not db.execute("SELECT 1 FROM sandbox_dialog WHERE event_key=?", (key,)).fetchone():
            row = db.execute("INSERT INTO messages(order_id,direction,body,created_at) VALUES(?,?,?,?)",
                             (self.case.id, direction, body, now()))
            db.execute("INSERT INTO sandbox_dialog VALUES(?,?)", (key, row.lastrowid))

    def decide(self):
        accepted = self.case.scenario != "rejected"
        terms = TERMS.get(self.case.id)
        if terms:
            offer = json.loads(self.store.query("SELECT proposal FROM sandbox_receipts WHERE project_id=?", (self.case.id,))[0]["proposal"])
            accepted = 500 <= offer["price"] <= terms[0] and 1 <= offer["days"] <= terms[1]
        with self.store.connection(immediate=True) as db:
            db.execute("UPDATE sandbox_receipts SET decision=? WHERE project_id=?",
                       ("accepted" if accepted else "rejected", self.case.id))
            self.exchange_message(db, "buyer-decision",
                                  terms[2] if terms and accepted else "Условия согласованы. Передаю входные данные. Нужен доступный для проверки файл."
                                  if accepted else "Выбран другой исполнитель.")
        self.store.mark_scout_stage(self.name, self.case.id, "responded", "Событие виртуального заказчика")
        self.store.mark_scout_stage(self.name, self.case.id, "ordered" if accepted else "closed", "Решение виртуального заказчика")
        self.change("awarded" if accepted else "offer_rejected",
                    "Принято предложение" if accepted else "Покупатель отклонил предложение")

    async def receive_attachment(self, order_id, path, revision):
        if self.case.id in OFFERS and revision not in (1, 2):
            raise PlatformError("Неизвестная ревизия")
        if revision_id(self.case.id, revision) != order_id:
            raise PlatformError("Вложение не относится к этому заказу")
        if self.case.scenario != "missing_source":
            temp = path.with_name(".incoming" + path.suffix)
            if self.case.id in OFFERS:
                if revision == 2 and path.name == "project.zip":
                    receipt = self.store.query("SELECT * FROM sandbox_deliveries WHERE revision=1")[0]
                    prior = self.root / "buyer" / receipt["name"]
                    if prior.is_symlink() or digest(prior) != receipt["digest"]:
                        raise OrderError("Предыдущая версия не подтверждена")
                    temp.write_bytes(prior.read_bytes())
                else:
                    temp.write_bytes(materials(self.case.id)[path.name])
            elif self.case.id in TRIALS:
                temp.write_text(ATTACHMENTS[self.case.id][path.name], encoding="utf-8")
            else:
                build_input(self.case, temp, revision)
            temp.replace(path)

    async def submit_delivery(self, order_id, artifact, revision, before_send):
        if self.case.id in OFFERS and revision not in (1, 2):
            raise PlatformError("Неизвестная ревизия")
        if revision_id(self.case.id, revision) != order_id:
            raise PlatformError("Результат не относится к этому заказу")
        if self.case.id in OFFERS and revision == 2 and not self.store.query(
                "SELECT 1 FROM sandbox_deliveries WHERE revision=1 AND verdict='revision_requested'"):
            raise PlatformError("Нет согласованного запроса правок")
        prior = self.store.query("SELECT digest,verdict FROM sandbox_deliveries WHERE revision=?", (revision,))
        if prior:
            if prior[0]["digest"] != digest(artifact):
                raise PlatformError("Для этой версии уже зарегистрирован другой файл")
            return prior[0]["verdict"]
        before_send()
        folder = self.root / "buyer"
        folder.mkdir(exist_ok=True)
        destination = folder / f"v{revision}-{artifact.name}"
        staged = destination.with_suffix(destination.suffix + ".incoming")
        shutil.copyfile(artifact, staged)
        staged.replace(destination)
        if digest(destination) != digest(artifact):
            raise OrderError("Виртуальный заказчик получил другой файл")
        if self.case.id in OFFERS:
            from .sandbox_buyer_checks import accept
            ok = await asyncio.to_thread(accept, self.case.id, revision, destination.read_bytes(),
                                         getattr(self, "runtime", None))
            verdict = ("revision_requested" if revision == 1 else "accepted") if ok else "customer_rejected"
        elif self.case.scenario == "revision" and revision == 1:
            verdict = "revision_requested"
        elif self.case.scenario == "result_rejected" or not judge(self.case, destination, revision):
            verdict = "customer_rejected"
        else:
            verdict = "accepted"
        if self.case.id in OFFERS:
            before_send()
            if digest(destination) != digest(artifact):
                raise OrderError("Материалы изменились за время независимой проверки")
        with self.store.connection(immediate=True) as db:
            db.execute("INSERT INTO sandbox_deliveries VALUES(?,?,?,?)", (revision, destination.name, digest(destination), verdict))
            self.exchange_message(db, f"buyer-delivery-{revision}",
                                  TERMS[self.case.id][4] if self.case.id in TERMS and verdict == "revision_requested"
                                  else "Дополните отчёт новым поставщиком и пересчитайте результат." if verdict == "revision_requested"
                                  else "Результат принят." if verdict == "accepted" else "Результат отклонён по критериям покупателя.")
        return verdict


def judge(case, artifact, revision):
    # Buyer-only acceptance checks. The assistant-facing payload never includes this rubric.
    from . import reusable_tools as tools
    if case.kind == "company_directory":
        rows = list(tools.read_csv(artifact, tools.DIRECTORY_FIELDS))
        return [item["website"] for item in rows] == ["https://north.example", "https://south.example"]
    if case.kind == "price_summary":
        rows = {row["item"]: row for row in tools.read_csv(artifact, ("item", "minimum_kopecks", "offers"))}
        return rows.get("Кабель", {}).get("minimum_kopecks") == ("19000" if revision > 1 else "21550")
    if case.kind == "clean_excel":
        return list(tools.workbook_rows(artifact))[-1] == (3, "Север", 95)
    if case.kind == "sales_summary":
        values = {row["category"]: int(row["amount_kopecks"]) for row in tools.read_csv(artifact, ("category", "amount_kopecks"))}
        return values == {"Основные": 8050 + case.variant * 100, "Подписки": 4515}
    if case.kind == "catalog_html":
        return list(tools.read_csv(artifact, ("item", "supplier", "amount"))) == [
            {"item": "Бумага A4", "supplier": "Линк", "amount": "315.25"},
            {"item": "Папка", "supplier": "Точка", "amount": "70.00"},
        ]
    if case.kind == "sales_chart":
        return list(tools.workbook_rows(artifact))[1:] == [("Основные", 80.5 + case.variant), ("Подписки", 45.15)]
    if case.kind == "bpmn":
        from defusedxml.ElementTree import parse

        return any(node.get("sourceRef") == "Approve" and node.get("targetRef") == "End"
                   for node in parse(artifact).getroot().iter())
    if case.kind == "erd":
        value = artifact.read_text(encoding="utf-8")
        return "Customer ||--o{ Request" in value and "Request ||--o{ Item" in value
    if case.kind == "api_docs":
        paths = json.loads(artifact.read_text(encoding="utf-8"))["paths"]
        if case.variant:
            return "409" in paths["/returns/{id}"]["delete"]["responses"]
        return "404" in paths["/products/{id}"]["get"]["responses"] and "201" in paths["/products"]["post"]["responses"]
    if case.kind == "intelligent":
        from .sandbox_verification import verify
        order = artifact.parent.parent / "orders" / case.id
        inputs = list((order / "input").glob("*")) + list((order / "sources").glob("research.json"))
        return not verify(case.id, case.brief, inputs, artifact)
    return "Создаётся уникальный номер" in artifact.read_text(encoding="utf-8")


class LocalAnalyst:
    """Assess stated deliverables and create priced proposals without inference calls."""
    async def analyze(self, projects):
        rows = []
        for item in projects:
            brief = item["description"]
            objectives = len(re.findall(r"извлеч|сравн|сформир|подготов|постро|опис|провер|очист|посчит|убра|свер", brief, re.I))
            input_available = "Входной файл предоставлен" in brief or "Стартовая публичная страница предоставлена" in brief
            ceiling = item["maximum_budget"] or 0
            score = min(98, 65 + 15 * bool(objectives) + 12 * input_available + 6 * (ceiling >= 500))
            draft = None
            if score >= 85:
                objective = brief.split(" Направление:", 1)[0]
                from .portfolio_catalog import relevant

                demos = relevant(item["title"] + " " + objective, limit=1)
                reference = f" Релевантная демонстрация в портфолио — «{demos[0]['title']}»." if demos else ""
                draft = {"title": item["title"][:75], "price": min(ceiling, 850 + 100 * min(3, objectives)), "days": 2,
                         "body": ("Подготовлю результат по согласованному файлу. " + objective
                                  + " Сверю состав результата с исходником, передам файл и краткое описание проверки." + reference)}
            rows.append({"project_id": item["project_id"], "score": score,
                         "reason": "Проверены формат, наличие входа, операция и бюджет.",
                         "actions": [] if draft else ["Уточнить предоставляемые данные"], "draft": draft})
        return CodexResult({"projects": rows}, "python", "deterministic", 0, {})


class QuotaPressure:
    async def analyze(self, projects):
        raise CodexLimitError("Тестовая недоступность квоты", launched=False)


class SandboxRun:
    def __init__(self, root, case, *, ai=False, model=None, guest=None, use_full_quota=False):
        self.root, self.case = Path(root).resolve(), case
        self.store = Store(self.root / "sandbox.sqlite3", simulation=True)
        self.market = SandboxMarketplace(self.store, case, self.root)
        previous = self.store.query("SELECT case_id,ai FROM sandbox_session WHERE id=1")
        if previous and (previous[0]["case_id"] != case.id or previous[0]["ai"] != int(ai)):
            raise ValueError("Каталог уже содержит другой запуск")
        if not previous:
            self.store.update(mode="sandbox", cold_start=True, daily_ai=1)
            self.store.write("INSERT INTO sandbox_session VALUES(1,?,'published',1,?)", (case.id, int(ai)))
            self.store.event("published", case.title)
        self.orders = OrderExecutor(self.root / "orders", self.store)
        self.ai = ai
        self.use_full_quota = use_full_quota and case.id in TRIALS and case.id not in OFFERS
        specialist = None
        if case.id in OFFERS:
            from .intelligent import IntelligentOrders
            from .project_container import ContainerProject
            from .sandbox_buyer_checks import vectors
            from .wasm import PythonGuest
            technical = case.kind == "technical_project"
            self.market.runtime = ContainerProject(IMAGE, wsl=True) if technical else None
            provider = model or Codex(ROOT / "skills", timeout=240, slot_dir=CODEX_SLOTS,
                                     daily_limit=lambda: self.store.settings()["runtime_daily_ai"])
            checks = {revision_id(case.id,r):list(vectors(case.id,r)) for r in (1,2)} if technical else {}
            specialist = IntelligentOrders(self.orders, provider, None, self.root / "tool-library",
                guest=guest or (None if technical else PythonGuest(fuel=120_000_000_000)),
                project_runtime=self.market.runtime, project_checks=checks)
        elif case.id in TRIALS:
            from .intelligent import IntelligentOrders
            from .sandbox_verification import verify

            specialist = IntelligentOrders(self.orders, model or Codex(ROOT / "skills", timeout=240, slot_dir=CODEX_SLOTS,
                                                                       use_full_quota=self.use_full_quota,
                                                                       concurrency=self.store.settings()["max_ai_concurrency"],
                                                                       daily_limit=lambda: self.store.settings()["runtime_daily_ai"]),
                                          lambda brief, inputs, file: verify(case.id, brief, inputs, file),
                                          self.root.parent / "tool-library", guest=guest)
        self.agency = Agency(self.store, [self.market], provider if case.id in OFFERS and ai else (Codex(ROOT / "skills") if ai and not specialist else LocalAnalyst()),
                             orders=self.orders, intelligent=specialist, ignore_daily_ai=self.use_full_quota,
                             stop_file=self.root / "stop.flag")
        self.store.recover()

    async def release_local_quota_pause(self):
        if not self.use_full_quota or self.market.state()["stage"] != "waiting_quota":
            return
        rows = self.store.query("SELECT error FROM agent_tasks WHERE order_id=? AND state='waiting_quota'", (self.case.id,))
        if not rows or any(row["error"] not in LOCAL_RESERVE_REASONS for row in rows):
            return
        quota = await self.agency.intelligent.model.quota()
        if quota.get("limit_reached") is not False or official_limit(quota)[0]:
            return
        with self.store.connection(immediate=True) as db:
            db.execute("UPDATE settings SET value=? WHERE key='ai_paused_until'", (json.dumps(""),))
            db.execute("UPDATE tasks SET available_at=? WHERE kind='order' AND state='pending'", (now(),))
        self.store.event("Диагностика квоты перед запуском", json.dumps(quota, ensure_ascii=False))
        self.market.change("queued", "Внутренняя пауза снята для согласованного запуска Sandbox")

    def status(self):
        state = self.market.state()
        result = self.store.query("SELECT id,status FROM orders")
        if self.case.id in OFFERS:
            result = [r for r in result if r["id"] == revision_id(self.case.id, state["revision"])]
        return {"mode": "SANDBOX", "run": self.root.name, "case": self.case.id,
                "stage": state["stage"], "revision": state["revision"],
                "order": result[0]["status"] if result else None,
                "halted": self.agency.stopped() or self.store.settings()["halted"],
                "free_connects": self.market.free_connects(),
                "ai_runs": self.store.query("SELECT count(*) AS n FROM usage")[0]["n"]}

    async def buyer_dialogue(self, revision):
        from .dag import Node
        key = self.case.id
        if key not in OFFERS or not self.ai or self.store.query(
                "SELECT 1 FROM sandbox_agreements WHERE revision=?", (revision,)):
            return ""
        history = self.store.query("SELECT direction,body FROM messages WHERE order_id=? ORDER BY id", (key,))
        specialist = self.agency.intelligent
        result = await specialist.dag.execute(f"{key}/terms/{revision}", [
            Node("reply", "Negotiator", lambda _: specialist.routes.negotiate(self.case.brief, history),
                 context=history)])
        return result["reply"]["draft_answer"].strip()

    def negotiate(self, revision, reply=""):
        with self.store.connection(immediate=True) as db:
            if db.execute("SELECT 1 FROM sandbox_agreements WHERE revision=?", (revision,)).fetchone():
                return True
            inbound = db.execute("""SELECT m.id,d.event_key FROM messages m LEFT JOIN sandbox_dialog d ON d.message_id=m.id
                WHERE m.order_id=? AND m.direction='inbound' ORDER BY m.id DESC LIMIT 1""", (self.case.id,)).fetchone()
            known = {"buyer-decision"} if revision == 1 else {f"buyer-delivery-{revision-1}", "qa-retry"}
            if not inbound or inbound["event_key"] not in known:
                return False
            proposal = json.loads(db.execute("SELECT proposal FROM sandbox_receipts WHERE project_id=?",
                                            (self.case.id,)).fetchone()[0])
            db.execute("INSERT INTO sandbox_agreements VALUES(?,?,?,?,?)",
                       (revision, inbound["id"], "confirmed", proposal["price"], proposal["days"]))
            if reply:
                self.market.exchange_message(db, f"reply-{revision}", reply, "outbound")
            if self.case.id in TERMS and revision == 1:
                self.market.exchange_message(db, "scope-confirmation", TERMS[self.case.id][3])
            self.market.exchange_message(db, f"agreement-{revision}",
                                         f"Принял версию {revision}. Цена и срок остаются согласованными.", "outbound")
        return True

    def settle(self):
        if self.case.id in OFFERS and not self.store.query(
                "SELECT 1 FROM sandbox_deliveries WHERE revision=2 AND verdict='accepted'"):
            raise OrderError("Оплата возможна только после приёмки правок")
        proposal = json.loads(self.store.query("SELECT proposal FROM sandbox_receipts WHERE project_id=?", (self.case.id,))[0]["proposal"])
        amount = proposal["price"] * 100
        self.store.record_finance(self.case.id, "income", amount, f"sandbox-{self.case.id}-income")
        self.store.record_finance(self.case.id, "commission", -(amount // 10), f"sandbox-{self.case.id}-commission")

    async def input(self, revision):
        if self.case.id in OFFERS:
            key = self.case.id
            oid = revision_id(key, revision)
            terms = TERMS[key]
            scope = self.case.brief + "\n" + terms[3] + ("\n" + terms[4] if revision == 2 else "")
            if revision == 2 and not self.store.query(
                    "SELECT 1 FROM sandbox_deliveries WHERE revision=1 AND verdict='revision_requested'"):
                raise OrderError("Уточнение второй версии ещё не получено")
            filename = {"29":"stock.xlsx","30":"transactions.csv","31":"directory.json"}.get(key,"project.zip")
            spec = dict(kind=self.case.kind, attachments=[filename], revision=revision)
            if revision == 1:
                agreement = self.store.query("SELECT * FROM sandbox_agreements WHERE revision=1")[0]
                spec["deadline"] = (datetime.now(timezone.utc)+timedelta(days=agreement["days"])).isoformat()
            else:
                spec["deadline"] = self.store.query("SELECT deadline FROM orders WHERE id=?", (key,))[0]["deadline"]
            directory = self.orders.workspace(oid)
            if not directory.exists():
                self.orders.create(oid, scope, spec, replaces=key if revision == 2 else None)
            elif (directory / "task.md").read_text(encoding="utf8") != scope:
                raise OrderError("Изменилось ТЗ текущей версии")
            for filename in spec["attachments"]:
                if not (directory / "input" / filename).exists():
                    await self.agency.receive_order_attachment(self.market, oid, filename, revision)
            return
        if self.case.id in TRIALS:
            spec = trial_requirements(self.case)
        else:
            spec = requirements(self.case, revision)
        if self.case.scenario == "late":
            spec["deadline"] = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        directory = self.orders.workspace(self.case.id)
        if not directory.exists():
            self.orders.create(self.case.id, self.case.brief, spec)
        else:
            (directory / "requirements.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        if self.case.id in TRIALS:
            (directory / "plan.md").write_text("Индивидуальный план Project Manager сохраняется в plan.json.\n", encoding="utf-8")
            filenames = spec["attachments"]
        else:
            (directory / "plan.md").write_text(
                f"# План заказа {self.case.id}\n\n{self.case.brief}\n\n"
                f"1. Принять файл {spec['source']} и проверить версию ТЗ {revision}.\n"
                f"2. Выполнить преобразование {spec['kind']}.\n"
                "3. Независимо проверить выход и его состав.\n"
                "4. Передать результат виртуальному покупателю на приёмку.\n", encoding="utf-8",
            )
            filenames = [spec["source"]]
        for filename in filenames:
            await self.agency.receive_order_attachment(self.market, self.case.id, filename, revision)

    async def step(self):
        state = self.market.state()
        stage, revision, scenario = state["stage"], state["revision"], self.case.scenario
        if stage in TERMINAL or self.agency.stopped() or self.store.settings()["halted"]:
            return
        if stage == "published":
            with self.orders.role("Scout", self.case.id):
                if scenario == "incomplete":
                    await self.agency.scan()
                    self.market.message("Уточнение: один лист, удаление дублей и пробелов. Исходная книга доступна.")
                    self.store.event("clarified", "Переговорщик получил дополнение к ТЗ")
                await self.agency.scan()
            with self.orders.role("CEO", self.case.id):
                self.agency.schedule_analysis()
            self.market.change("analyzing", "Карточка передана на проверку выполнимости")
        elif stage in {"analyzing", "offer_uncertain"}:
            if await self.market.reconcile(self.case.id):
                await self.agency.reconcile()
                if stage == "offer_uncertain":
                    self.store.update(paused=False)
                self.market.change("proposal_received", "Получение отклика подтверждено после восстановления")
                return
            if stage == "offer_uncertain":
                return
            if scenario == "quota" and not self.ai and not self.store.query("SELECT 1 FROM events WHERE label='quota_pause'"):
                self.agency.codex = QuotaPressure()
                await self.agency.process_one()
                if not self.store.settings()["ai_paused_until"]:
                    raise RuntimeError("Оркестратор не зафиксировал паузу")
                self.market.change("quota_pause", "Ограничение сохранено, задача осталась в очереди")
                return
            with self.orders.role("Analyst", self.case.id):
                await self.agency.process_one()
            if self.store.settings()["ai_paused_until"] > now():
                self.market.change("analysis_blocked", "Реальная квота не позволяет продолжать")
                return
            with self.orders.role("Sales", self.case.id):
                if not await self.agency.send_one():
                    state = self.store.query("SELECT status FROM offers WHERE platform='sandbox' AND project_id=?", (self.case.id,))
                    uncertain = state and state[0]["status"] == "unknown"
                    self.market.change("offer_uncertain" if uncertain else "analysis_blocked",
                                       "Требуется сверка квитанции без повторной отправки" if uncertain
                                       else "Нет подходящего подтверждённого предложения или бесплатного коннекта")
        elif stage == "quota_pause":
            self.store.update(ai_paused_until="")
            self.store.write("UPDATE tasks SET available_at=? WHERE kind='analyze' AND state='pending'", (now(),))
            self.agency.codex = LocalAnalyst()
            self.market.change("analyzing", "Смоделировано наступление времени возобновления")
        elif stage == "proposal_received":
            self.market.decide()
        elif stage in {"awarded", "revision_requested"}:
            if stage == "revision_requested":
                revision += 1
            with self.orders.role("Negotiator", self.case.id):
                try:
                    reply = await self.buyer_dialogue(revision)
                except CodexLimitError:
                    self.store.event("waiting_quota", "Переговоры ожидают доступной квоты")
                    return
                if self.agency.stopped() or self.store.settings()["halted"]:
                    return
                if not self.negotiate(revision, reply):
                    self.market.change("needs_review", "Неподтверждённое сообщение. Условия не изменены")
                    return
            with self.orders.role("Project Manager", self.case.id):
                await self.input(revision)
                self.agency.enqueue_order(revision_id(self.case.id, revision))
            self.market.change("queued", "Входные данные сохранены в рабочей папке", revision=revision)
        elif stage in {"queued", "waiting_quota"}:
            if scenario == "restart" and not self.store.query("SELECT 1 FROM events WHERE label='worker_restarted'"):
                self.store.take(["order"])
                restarted = SandboxRun(self.root, self.case, ai=self.ai)
                self.store, self.market, self.orders, self.agency = restarted.store, restarted.market, restarted.orders, restarted.agency
                self.store.event("worker_restarted", "SQLite и очередь открыты заново после прерванного запуска")
            await self.agency.process_one()
            outcome = self.store.query("SELECT status FROM orders WHERE id=?", (revision_id(self.case.id, revision),))[0]["status"]
            if outcome == "waiting_quota":
                if stage != outcome:
                    self.market.change(outcome, "Задача и журнал ролей сохранены до доступности квоты")
                return
            if outcome != "qa_passed":
                terminal = "source_unavailable" if scenario == "missing_source" else (
                    "expired" if outcome == "expired" else "needs_review")
                self.market.change(terminal, "Выдача заблокирована")
                return
            self.market.change("qa_passed", "Выход прошёл локальную независимую сверку")
        elif stage == "qa_passed":
            if scenario == "qa_failure" and revision == 1 and not self.store.query("SELECT 1 FROM events WHERE label='qa_blocked'"):
                order = self.orders.workspace(self.case.id)
                report = json.loads((order / "qa/result.json").read_text(encoding="utf-8"))
                (order / "output" / report["file"]).write_bytes(b"Test: corrupted artifact")
                try:
                    await self.agency.deliver_order(self.market, revision_id(self.case.id, revision), revision, approved=True)
                except OrderError:
                    with self.store.connection(immediate=True) as db:
                        self.market.exchange_message(db, "qa-retry", "Контрольная сумма изменилась. Нужен повторный расчёт.")
                    self.market.change("qa_blocked", "Повреждённый файл не передан")
                else:
                    raise RuntimeError("QA допустил подменённый файл")
                return
            verdict = await self.agency.deliver_order(self.market, revision_id(self.case.id, revision), revision, approved=True)
            if verdict == "accepted":
                with self.orders.role("Finance", self.case.id):
                    self.settle()
            status = "revision_required" if verdict == "revision_requested" and self.case.id in OFFERS else verdict
            self.store.write("UPDATE orders SET status=?,updated_at=? WHERE id=?",
                             (status, now(), revision_id(self.case.id, revision)))
            if verdict in {"accepted", "customer_rejected"}:
                self.store.mark_scout_stage(self.market.name, self.case.id, "closed", "Виртуальный заказчик завершил приёмку")
            self.market.change(verdict, "Виртуальный покупатель проверил полученный файл")
        elif stage == "qa_blocked":
            self.market.change("revision_requested", "Повторный запуск исполнителя")

    async def run(self, *, steps=30, on_progress=None):
        await self.release_local_quota_pause()
        for _ in range(steps):
            old = self.market.state()["stage"]
            if old in TERMINAL or self.agency.stopped() or self.store.settings()["halted"]:
                break
            await self.step()
            current = self.status()
            if on_progress and current["stage"] != old:
                await on_progress(current)
            if current["stage"] == "waiting_quota" or current["stage"] == old:
                break
        return self.status()


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("telegram")
    sub.add_parser("runtime-install")
    parallel = sub.add_parser("parallel", help="Проверить пересечение процессов Codex в двух заказах Sandbox")
    parallel.add_argument("--id", required=True)
    parallel.add_argument("--ai-concurrency", type=int, choices=range(1, 17), default=3, metavar="1..16")
    trial = sub.add_parser("trial", help="Запустить или продолжить незнакомый заказ в Sandbox")
    trial.add_argument("case", choices=TRIALS)
    trial.add_argument("--id", required=True)
    trial.add_argument("--steps", type=int, default=30)
    trial.add_argument("--use-full-quota", action="store_true",
                       help="Убрать внутренний резерв и дневной предел только для этого запуска Sandbox")
    audit = sub.add_parser("trial-report", help="Журнал назначения задач, проверки и расхода квоты")
    audit.add_argument("--id", required=True)
    for label in ("run", "status", "portfolio"):
        command = sub.add_parser(label)
        command.add_argument("case", choices=BY_ID if label == "run" else {**BY_ID, **TRIALS})
        command.add_argument("--id")
        command.add_argument("--ai", action="store_true")
        if label == "run":
            command.add_argument("--steps", type=int, default=30)
    args = parser.parse_args()
    if args.command == "list":
        for case in (*CASES, *TRIALS.values()):
            print(f"{case.id}  {case.category:18} {case.title} [{case.scenario}]")
        return
    if args.command == "telegram":
        with run_lease(ROOT / "state" / "telegram-operator"):
            asyncio.run(telegram_only())
        return
    if args.command == "runtime-install":
        from .wasm import install
        print(install())
        return
    if args.command == "parallel":
        from .sandbox_parallel import run_parallel

        if not re.fullmatch(r"parallel-[A-Za-z0-9][A-Za-z0-9_-]{0,45}", args.id):
            parser.error("Для этой проверки требуется ID, начинающийся с parallel-")
        root = (SANDBOX_ROOT / args.id).resolve()
        if root.parent != SANDBOX_ROOT.resolve():
            parser.error("Путь выходит из Sandbox")
        with run_lease(root):
            result = asyncio.run(run_parallel(root, ROOT / "skills", args.ai_concurrency))
        if not result["within_order_proven"] or not result["across_orders_proven"]:
            raise SystemExit(2)
        return
    if args.command == "trial-report":
        name = args.id
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,55}", name):
            parser.error("Недопустимый идентификатор запуска")
        root = (SANDBOX_ROOT / name).resolve()
        if root.parent != SANDBOX_ROOT.resolve() or not (root / "sandbox.sqlite3").is_file():
            parser.error("Тестовый запуск отсутствует")
        print(json.dumps(trial_report(root), ensure_ascii=False, indent=2))
        return
    name = args.id or f"case-{args.case}"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,55}", name):
        parser.error("Недопустимый идентификатор запуска")
    root = (SANDBOX_ROOT / name).resolve()
    if name in {"control", "tool-library"} or root.parent != SANDBOX_ROOT.resolve() or (
        args.command in {"status", "portfolio"} and not (root / "sandbox.sqlite3").is_file()
    ):
        parser.error("Тестовый запуск отсутствует или путь выходит из Sandbox")
    if args.command == "status":
        print(json.dumps(read_status(root), ensure_ascii=False))
        return
    with run_lease(root):
        case = {**BY_ID, **TRIALS}[args.case]
        sandbox = SandboxRun(root, case, ai=True if case.id in TRIALS else args.ai,
                             use_full_quota=getattr(args, "use_full_quota", False))
        result = export_portfolio(sandbox) if args.command == "portfolio" else asyncio.run(sandbox.run(steps=args.steps))
    print(json.dumps(result, ensure_ascii=False))


def read_status(root):
    uri = (Path(root).resolve() / "sandbox.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        case_id, stage, revision = db.execute("SELECT case_id,stage,revision FROM sandbox_session").fetchone()
        events = [label for label, in db.execute("SELECT label FROM events ORDER BY id") if label in TIMELINE]
    return {"case": case_id, "stage": stage, "revision": revision, "events": events}


def accepted_artifact(root):
    root = Path(root).resolve()
    state = read_status(root)
    if state["stage"] != "accepted":
        raise OrderError("Виртуальный покупатель ещё не принял результат")
    uri = (root / "sandbox.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        receipt = db.execute("SELECT name,digest FROM sandbox_deliveries WHERE revision=? AND verdict='accepted'",
                             (state["revision"],)).fetchone()
    if receipt is None:
        raise OrderError("Отсутствует квитанция покупателя")
    folder = (root / "buyer").resolve()
    artifact = (folder / receipt[0]).resolve()
    if folder.parent != root or artifact.parent != folder or not artifact.is_file() or digest(artifact) != receipt[1]:
        raise OrderError("Сохранённый файл разошёлся с квитанцией")
    return artifact


def trial_report(root):
    state = read_status(root)
    if state["case"] not in TRIALS:
        raise ValueError("Запуск не относится к интеллектуальным заказам")
    uri = (root / "sandbox.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        roles = [dict(row) for row in db.execute("""SELECT role,attempt,state,model AS planned_model,effort,error,
            json_extract(input,'$.task') AS task, json_extract(input,'$.inputs.from') AS upstream,
            CASE WHEN role='QA' THEN json_extract(output,'$.defects') END AS defects FROM agent_tasks ORDER BY rowid""")]
        usage = [dict(row) for row in db.execute("""SELECT model,effort,seconds,input_tokens,output_tokens,cached_input_tokens,outcome
            FROM usage ORDER BY id""")]
        deliveries = [dict(row) for row in db.execute("SELECT revision,name,digest,verdict FROM sandbox_deliveries ORDER BY revision")]
        reset = json.loads(db.execute("SELECT value FROM settings WHERE key='ai_paused_until'").fetchone()[0])
    scripts = sorted(path.name for path in (root / "orders" / state["case"] / "scripts").glob("tool-v*.py"))
    return {**state, "roles": roles, "ai_usage": usage, "scripts": scripts, "deliveries": deliveries, "retry_after_utc": reset}


@contextmanager
def run_lease(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "run.lock").open("a+b") as lease:
        if lease.tell() == 0:
            lease.write(b"1")
            lease.flush()
        lease.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Этот запуск Sandbox уже работает") from None
        yield


def export_portfolio(run):
    state = run.market.state()
    if state["stage"] != "accepted":
        raise OrderError("В портфолио допускается только принятое демо с пройденным QA")
    directory = run.orders.workspace(run.case.id)
    evidence = run.orders.confined(directory / "qa/result.json", directory / "qa")
    report = json.loads(evidence.read_text(encoding="utf-8"))
    source = run.orders.confined(directory / "output" / report["file"], directory / "output")
    receipt = run.store.query("SELECT digest FROM sandbox_deliveries WHERE revision=? AND verdict='accepted'",
                              (state["revision"],))
    if report["status"] != "qa_passed" or not receipt or digest(source) != receipt[0]["digest"]:
        raise OrderError("Текущий файл не совпадает с принятым результатом")
    target = ROOT / "portfolio" / run.root.name
    target.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(source, target / source.name)
    evidence = {"qa": "passed", "buyer": "accepted", "revision": state["revision"],
                "artifact_sha256": receipt[0]["digest"], "metrics": report["metrics"]}
    (target / "QA.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    from .orders import ROLES
    role = ROLES.get(run.case.kind, "Data")
    (target / "README.md").write_text(
        f"# {run.case.title}\n\nДемонстрационный заказ Sandbox. Данные синтетические.\n\n"
        f"**Задача.** {run.case.brief}\n\n**Исполнение.** Python, сценарий {run.case.kind}, специалист {role}.\n\n"
        f"**Результат.** {source.name}. Сверка состава или расчётов зафиксирована в QA.json. "
        "Виртуальный заказчик принял файл. Реальных заказов и отзывов на Kwork этот пример не создаёт.\n",
        encoding="utf-8",
    )
    return {"portfolio": str(target), "sha256": digest(source)}


async def telegram_only():
    from .telegram import Telegram
    env = ROOT / ".env"
    if not env.is_file():
        raise SystemExit("Для Telegram сначала выполните configure-telegram.py. CLI Sandbox доступен без токена.")
    config = dict(
        line.strip().split("=", 1) for line in env.read_text(encoding="utf-8-sig").splitlines()
        if line.strip().startswith(("TELEGRAM_OWNER_ID=", "TELEGRAM_BOT_TOKEN="))
    )
    owner = config.get("TELEGRAM_OWNER_ID", "")
    token = config.get("TELEGRAM_BOT_TOKEN", "")
    if not owner.isdecimal() or int(owner) <= 0 or ":" not in token:
        raise SystemExit("Проверьте числовой Telegram User ID и токен бота в локальном .env.")
    store = Store(SANDBOX_ROOT / "control" / "telegram.sqlite3", simulation=True)
    orders = OrderExecutor(SANDBOX_ROOT / "control" / "orders", store)
    telegram = Telegram(token, int(owner), Agency(store, []), orders, sandbox_only=True)
    await telegram.run()


if __name__ == "__main__":
    cli()
