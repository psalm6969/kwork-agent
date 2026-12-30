"""Local marketplace transport and deterministic customer. No Kwork transport is loaded."""
import argparse
from dataclasses import asdict
from hashlib import sha256
from itertools import combinations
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
from zipfile import BadZipFile

from .codex import CODEX_SLOTS, Codex, CodexError, CodexLimitError, CodexResult, official_limit
from .engine import Agency
from .materials import Material, publish
from .orders import OrderError, OrderExecutor, digest
from .platform import PlatformError, Project, ProjectPage, Submission
from .scout import published_at
from .sandbox_commercial import OFFERS, TERMS, IMAGE, materials, order_id as revision_id
from .sandbox_cases import BY_ID, CASES, build_input, requirements
from .sandbox_public import PublicCase, public_batch, buyer_review, public_order_id, amendment
from .sandbox_trials import ATTACHMENTS, TRIALS, requirements as trial_requirements
from .store import Store, now

TRIALS = ChainMap(OFFERS, TRIALS)

ROOT = Path(__file__).resolve().parents[1]
SANDBOX_ROOT = ROOT / "state" / "sandbox"
TERMINAL = {"terms_unresolved", "accepted", "offer_rejected", "source_unavailable", "needs_review",
            "expired", "customer_rejected", "analysis_blocked"}
TIMELINE = TERMINAL | {"negotiating", "published", "analyzing", "proposal_received", "awarded", "queued", "clarified",
                       "qa_passed", "buyer_wait", "qa_blocked", "quota_pause", "worker_restarted", "revision_requested", "waiting_quota",
                       "offer_uncertain"}
LOCAL_RESERVE_REASONS = {"Достигнут внутренний резерв подписки", "Достигнут резерв подписки или предел Codex"}

TABLES = """
CREATE TABLE IF NOT EXISTS sandbox_session (
 id INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE, stage TEXT NOT NULL,
 revision INTEGER NOT NULL, ai INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_listings (case_id TEXT PRIMARY KEY, cards TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sandbox_receipts (
 project_id TEXT PRIMARY KEY, proposal TEXT NOT NULL, decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandbox_deliveries (
 case_id TEXT NOT NULL, revision INTEGER NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL, verdict TEXT NOT NULL,
 PRIMARY KEY(case_id,revision)
);
CREATE TABLE IF NOT EXISTS sandbox_wallet (
 id INTEGER PRIMARY KEY CHECK(id=1), free_connects INTEGER NOT NULL CHECK(free_connects>=0)
);
CREATE TABLE IF NOT EXISTS sandbox_dialog (
 event_key TEXT PRIMARY KEY, message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id)
);
CREATE TABLE IF NOT EXISTS sandbox_preflight (
 case_id TEXT NOT NULL, filename TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(case_id,filename)
);
CREATE TABLE IF NOT EXISTS sandbox_agreements (
 case_id TEXT NOT NULL, revision INTEGER NOT NULL, inbound_id INTEGER NOT NULL, outcome TEXT NOT NULL,
 price_rubles INTEGER NOT NULL, days INTEGER NOT NULL, PRIMARY KEY(case_id,revision)
);
"""


def migrate_market(store):
    """Re-key the single-customer database in one SQLite transaction."""
    with store.connection(immediate=True) as db:
        if any(r[1] == "case_id" for r in db.execute("PRAGMA table_info(sandbox_deliveries)")):
            return
        for table in ("sandbox_session", "sandbox_deliveries", "sandbox_agreements"):
            db.execute(f"ALTER TABLE {table} RENAME TO old_{table}")
            db.execute(next(stmt for stmt in TABLES.split(";") if f" {table} (" in stmt))
            prefix = "" if table == "sandbox_session" else "(SELECT case_id FROM sandbox_session),"
            db.execute(f"INSERT INTO {table} SELECT {prefix}* FROM old_{table}")
            db.execute(f"DROP TABLE old_{table}")
        db.execute("""UPDATE sandbox_dialog SET event_key=(SELECT case_id FROM sandbox_session)||'/'||event_key""")


class SandboxMarketplace:
    name = "sandbox"

    def __init__(self, store, case, root, *, listings=(), page_size=10):
        if not store.simulation:
            raise PlatformError("Sandbox требует отдельную тестовую SQLite")
        self.store, self.case, self.root = store, case, root
        self.public = isinstance(case, PublicCase)
        self.buyer_review = None
        self.terms = ((case.budget, case.days, case.brief.splitlines()[-1], case.scope)
                      if self.public else TERMS.get(case.id))
        if self.public and case.pilot:
            time_limit = f" в течение {case.pilot_hours} ч." if case.pilot_hours else ""
            waiting = "Время ожидания ответа исключено из срока." if case.exclude_wait else "Ожидание не продлевает общий срок."
            self.terms = (*self.terms[:3],case.scope+"\nДо полной работы требуется согласовать пилот"+
                          time_limit+": "+case.pilot+". "+waiting)
        self.page_size = max(1, page_size)
        self.clients = {}
        with store.connection() as db:
            db.executescript(TABLES)
            db.execute("INSERT OR IGNORE INTO sandbox_wallet SELECT 1,3-count(*) FROM sandbox_receipts")

        migrate_market(store)
        if listings:
            self.listings = listings

    @property
    def listings(self):
        saved = self.store.query("SELECT cards FROM sandbox_listings WHERE case_id=?", (self.case.id,))
        return tuple(Project(**item) for item in json.loads(saved[0]["cards"])) if saved else ()

    @listings.setter
    def listings(self, items):
        self.store.write("INSERT OR REPLACE INTO sandbox_listings VALUES(?,?)",
                         (self.case.id, json.dumps([asdict(p) for p in items], ensure_ascii=False)))

    def change(self, stage, message="", revision=None):
        with self.store.connection(immediate=True) as db:
            if revision is None:
                db.execute("UPDATE sandbox_session SET stage=? WHERE case_id=?", (stage, self.case.id))
            else:
                db.execute("UPDATE sandbox_session SET stage=?,revision=? WHERE case_id=?", (stage, revision, self.case.id))
            db.execute("INSERT INTO events(label,info,created_at) VALUES (?,?,?)", (stage, message[:300], now()))

    def state(self):
        return self.store.query("SELECT * FROM sandbox_session WHERE case_id=?", (self.case.id,))[0]

    async def scan(self):
        if not self.clients:
            return self._cards()
        return [p for client in self.clients.values() for p in client._cards()]

    def _cards(self):
        case = self.case
        if self.state()["stage"] not in {"published", "analyzing"}:
            return []
        incomplete = case.scenario == "incomplete" and not self.store.query(
            "SELECT 1 FROM events WHERE label='clarified' LIMIT 1"
        )
        brief = case.brief
        if incomplete:
            brief = "Требуется уточнение объёма. Покупатель предоставит данные позже."
        elif not self.public:
            data = "Стартовая публичная страница предоставлена" if case.id == "26" else "Входной файл предоставлен заказчиком"
            brief += f" {data}. Нужен один проверяемый итоговый файл."
        event = self.store.query("SELECT created_at FROM events WHERE label='published' ORDER BY id LIMIT 1")
        budget, days = self.terms[:2] if self.terms else (1800, 2)
        if case.id in TERMS:
            brief += f" Бюджет до {budget} руб., срок до {days} дн."
        return [Project(self.name, case.id, f"https://sandbox.invalid/projects/{case.id}", case.title,
                        brief, None if self.public else 500, budget, f"{days} дн." if self.terms else "2 дня", event[0]["created_at"] if event else None, case.category), *self.listings]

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
            if proposal.project_id in self.clients:
                return await self.clients[proposal.project_id].submit(proposal, before_click)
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

    def exchange_message(self, db, key, body, direction="inbound", *, created_at=None):
        key = f"{self.case.id}/{key}"
        if not db.execute("SELECT 1 FROM sandbox_dialog WHERE event_key=?", (key,)).fetchone():
            row = db.execute("INSERT INTO messages(order_id,direction,body,created_at) VALUES(?,?,?,?)",
                             (self.case.id, direction, body, created_at or now()))
            db.execute("INSERT INTO sandbox_dialog VALUES(?,?)", (key, row.lastrowid))

    @staticmethod
    def sheet_profile(sheet):
        """Profile a complete synthetic source, without inferring any business rule."""
        iterator = sheet.values
        headers = list(next(iterator, ()))
        if not 1 <= len(headers) <= 8 or len(set(headers)) != len(headers):
            return {"profile": "unsupported headers"}
        rows = []
        for row in iterator:
            if len(rows) >= 20000 or len(row) != len(headers):
                return {"profile": "not fully scanned"}
            rows.append(tuple(str(x).strip().upper() if x is not None else "" for x in row))
        keys = []
        for width in range(1, min(3, len(headers))+1):
            for cols in combinations(range(len(headers)), width):
                if rows and len({tuple(row[c] for c in cols) for row in rows}) == len(rows):
                    keys.append([headers[c] for c in cols])
        return {"complete_rows":len(rows), "unique_column_sets_after_trim_upper":keys,
                "cell_types":[sorted({type(v).__name__ for v in col}) for col in zip(*sheet.iter_rows(min_row=2, max_row=5, values_only=True))]}

    def supplement(self):
        """Describe only public customer inputs. No evaluator, computed answers or private criteria."""
        from io import BytesIO
        from zipfile import ZipFile
        from .privacy import mask_value

        def structure(value, depth=0):
            if depth > 5:
                return type(value).__name__
            if isinstance(value, dict):
                return {k: structure(v, depth+1) for k,v in list(value.items())[:24]}
            if isinstance(value, list):
                objects = [o for o in value if isinstance(o, dict)]
                common = sorted(set.intersection(*(set(o) for o in objects))) if objects else []
                return {"count":len(value), "common_fields":common[:24],
                        "first":structure(value[0], depth+1) if value else None}
            return str(value)[:180]

        preview = {}
        for name, data in materials(self.case.id).items():
            if name.endswith(".json"):
                preview[name] = structure(json.loads(data))
            elif name.endswith(".zip"):
                with ZipFile(BytesIO(data)) as archive:
                    preview[name] = {n: archive.read(n).decode("utf-8")[:500]
                                     for n in archive.namelist()[:12] if n.endswith((".py", ".md"))}
            elif name.endswith(".xlsx"):
                from openpyxl import load_workbook
                book = load_workbook(BytesIO(data), read_only=True)
                try:
                    profiles = {ws.title:self.sheet_profile(ws) for ws in book}
                    checksum = sha256(data).hexdigest()
                    self.store.write("INSERT OR IGNORE INTO sandbox_preflight VALUES(?,?,?)",
                                     (self.case.id, name, checksum))
                    self.check_preflight(name, data)
                    preview[name] = {"attachment_received":True, "bytes":len(data),
                                     "full_file_profile":profiles,
                                     "sample":{ws.title:list(ws.iter_rows(max_row=4, values_only=True)) for ws in book}}
                finally:
                    book.close()
            elif name.endswith(".csv"):
                preview[name] = data.decode("utf8").splitlines()[:4]
        return mask_value(preview)

    def decide(self):
        accepted = self.case.scenario != "rejected"
        terms = self.terms
        if terms:
            offer = json.loads(self.store.query("SELECT proposal FROM sandbox_receipts WHERE project_id=?", (self.case.id,))[0]["proposal"])
            accepted = 500 <= offer["price"] <= terms[0] and 1 <= offer["days"] <= terms[1]
        pending = bool(accepted and terms and self.state()["ai"])
        with self.store.connection(immediate=True) as db:
            db.execute("UPDATE sandbox_receipts SET decision=? WHERE project_id=?",
                       ("interested" if pending else "accepted" if accepted else "rejected", self.case.id))
            self.exchange_message(db, "buyer-decision",
                                  terms[2] if terms and accepted else "Условия согласованы. Передаю входные данные. Нужен доступный для проверки файл."
                                  if accepted else "Выбран другой исполнитель.")
        self.store.mark_scout_stage(self.name, self.case.id, "responded", "Событие виртуального заказчика")
        if pending:
            self.change("negotiating", "Покупатель заинтересован, обязательства ещё не согласованы")
            return
        self.store.mark_scout_stage(self.name, self.case.id, "ordered" if accepted else "closed", "Решение виртуального заказчика")
        self.change("awarded" if accepted else "offer_rejected",
                    "Принято предложение" if accepted else "Покупатель отклонил предложение")

    def check_preflight(self, name, data):
        rows = self.store.query("SELECT digest FROM sandbox_preflight WHERE case_id=? AND filename=?",
                                (self.case.id, name))
        if rows and rows[0]["digest"] != sha256(data).hexdigest():
            raise OrderError("Исходное вложение изменилось после переговоров")

    def order_key(self, revision):
        return public_order_id(self.case.id,revision) if self.public else revision_id(self.case.id,revision)

    def phase_allowed(self,revision):
        if type(revision)!=int or revision<0:
            return False
        if revision==0:
            return bool(self.case.pilot)
        if self.case.pilot and self.delivery_verdict(0)!="approved":
            return False
        return revision==1 or self.delivery_verdict(revision-1)=="revision_requested"

    async def receive_attachment(self, order_id, path, revision):
        if self.case.id in OFFERS and revision not in (1, 2):
            raise PlatformError("Неизвестная ревизия")
        if self.order_key(revision) != order_id:
            raise PlatformError("Вложение не относится к этому заказу")
        if self.case.scenario != "missing_source":
            temp = path.with_name(".incoming" + path.suffix)
            if self.public:
                if not self.phase_allowed(revision) or path.name not in self.case.attachments or not self.store.query(
                        "SELECT 1 FROM sandbox_dialog WHERE event_key=?", (self.case.id + "/scope-confirmation",)):
                    raise PlatformError("Вложение не передано заказчиком")
                temp.write_bytes(self.case.attachments[path.name])
            elif self.case.id in OFFERS:
                if revision == 2 and path.name == "project.zip":
                    receipt = self.store.query("SELECT * FROM sandbox_deliveries WHERE case_id=? AND revision=1", (self.case.id,))[0]
                    prior = self.root / "buyer" / receipt["name"]
                    if prior.is_symlink() or digest(prior) != receipt["digest"]:
                        raise OrderError("Предыдущая версия не подтверждена")
                    temp.write_bytes(prior.read_bytes())
                else:
                    data = materials(self.case.id)[path.name]
                    self.check_preflight(path.name, data)
                    temp.write_bytes(data)
            elif self.case.id in TRIALS:
                temp.write_text(ATTACHMENTS[self.case.id][path.name], encoding="utf-8")
            else:
                build_input(self.case, temp, revision)
            temp.replace(path)

    def delivery_verdict(self, revision):
        receipts = self.store.query(
            "SELECT name,digest,verdict FROM sandbox_deliveries WHERE case_id=? AND revision=?",
            (self.case.id, revision))
        if not receipts:
            return None
        receipt = receipts[0]
        name = receipt["name"]
        file = self.root / "buyer" / name
        if (Path(name).name != name or file.resolve() != file or not file.is_file()
                or digest(file) != receipt["digest"]):
            raise OrderError("Не подтверждён сохранённый файл покупателя")
        verdict = receipt["verdict"]
        if self.public and revision==0 and self.case.pilot:
            if verdict not in {"approved","customer_rejected"}:
                raise OrderError("Неподтверждённый пилот")
            return verdict
        if verdict not in {"accepted", "revision_requested", "customer_rejected"}:
            raise OrderError("Неизвестное решение покупателя")
        if self.case.id in OFFERS and (revision not in (1, 2)
                or verdict == "accepted" and revision != 2
                or verdict == "revision_requested" and revision != 1):
            raise OrderError("Квитанция не соответствует ревизии")
        return verdict

    async def submit_delivery(self, order_id, artifact, revision, before_send):
        if not isinstance(artifact, Material):
            raise PlatformError("Требуется неизменяемый снимок артефакта")
        if not artifact.name or Path(artifact.name).name != artifact.name or artifact.name in (".", ".."):
            raise PlatformError("Недопустимое имя артефакта")
        checksum = artifact.checksum
        if self.case.id in OFFERS and revision not in (1, 2):
            raise PlatformError("Неизвестная ревизия")
        if self.order_key(revision) != order_id:
            raise PlatformError("Результат не относится к этому заказу")
        if self.public and not self.phase_allowed(revision):
            raise OrderError("Нет подтверждённого пилота или неверная фаза")
        if self.case.id in OFFERS and revision == 2 and not self.store.query(
                "SELECT 1 FROM sandbox_deliveries WHERE case_id=? AND revision=1 AND verdict='revision_requested'", (self.case.id,)):
            raise PlatformError("Нет согласованного запроса правок")
        prior = self.store.query("SELECT digest,verdict FROM sandbox_deliveries WHERE case_id=? AND revision=?", (self.case.id, revision))
        if prior:
            if prior[0]["digest"] != checksum:
                raise PlatformError("Для этой версии уже зарегистрирован другой файл")
            return prior[0]["verdict"]
        before_send()
        folder = self.root / "buyer"
        folder.mkdir(exist_ok=True)
        prefix = self.case.id + "-" if self.clients or self.public else ""
        destination = folder / f"{prefix}v{revision}-{artifact.name}"
        if folder.resolve()!=folder or destination.resolve()!=destination:
            raise OrderError("Недопустимая папка покупателя")
        if not self.public or not destination.exists():
            publish(destination, artifact.data)
        if digest(destination) != checksum:
            raise OrderError("Виртуальный заказчик получил другой файл")
        if self.public:
            if not self.buyer_review:
                raise OrderError("Нет независимой покупательской приёмки")
            with self.store.connection(immediate=True) as db:
                self.exchange_message(db,f"submitted-{revision}",json.dumps([destination.name,checksum]),"outbound")
            receipt = await self.buyer_review(order_id, revision, artifact)
            if receipt is None:
                before_send()
                return "buyer_wait"
            if (not isinstance(receipt, dict) or receipt.get("order_id") != order_id
                    or type(receipt.get("revision")) is not int or receipt.get("revision") != revision or receipt.get("sha256") != checksum
                    or receipt.get("verdict") not in (("approved","customer_rejected") if revision==0 else
                                                      ("accepted","customer_rejected","revision_requested"))):
                raise OrderError("Неподтверждённая квитанция независимой приёмки")
            verdict = receipt["verdict"]
            if "amendment" in receipt:
                if verdict not in ("approved","revision_requested"):
                    raise OrderError("Изменения не относятся к следующему этапу")
                amendment(receipt["amendment"])
            if verdict=="revision_requested":
                if self.case.revision_limit is not None and revision>self.case.revision_limit:
                    raise OrderError("Дополнительный цикл правок не согласован")
                from .privacy import has_credentials
                changes = receipt.get("changes")
                if not isinstance(changes,str) or not changes.strip() or len(changes)>1500 or has_credentials(changes):
                    raise OrderError("Нужно публичное описание правки без секретов")
            before_send()
        elif self.case.id in OFFERS:
            from .sandbox_buyer_checks import accept
            try:
                ok = await asyncio.to_thread(accept, self.case.id, revision, artifact.data,
                                             getattr(self, "runtime", None))
            except BadZipFile:
                # A broken delivery belongs to this customer, not the other active orders.
                self.store.event("Некорректный архив", f"{order_id}: версия {revision}")
                ok = False
            verdict = ("revision_requested" if revision == 1 else "accepted") if ok else "customer_rejected"
        elif self.case.scenario == "revision" and revision == 1:
            verdict = "revision_requested"
        elif self.case.scenario == "result_rejected" or not judge(
                self.case, artifact, revision, self.root / "orders" / self.case.id):
            verdict = "customer_rejected"
        else:
            verdict = "accepted"
        if self.case.id in OFFERS:
            before_send()
        if digest(destination) != checksum:
            raise OrderError("Материалы изменились за время независимой проверки")
        with self.store.connection(immediate=True) as db:
            db.execute("INSERT INTO sandbox_deliveries VALUES(?,?,?,?,?)", (self.case.id, revision, destination.name, checksum, verdict))
            if self.public and "amendment" in receipt:
                self.exchange_message(db,f"change-{revision+1}",json.dumps(receipt["amendment"],ensure_ascii=False,sort_keys=True))
            self.exchange_message(db, f"buyer-delivery-{revision}",
                                  changes if self.public and verdict=="revision_requested" else
                                  TERMS[self.case.id][4] if self.case.id in TERMS and verdict == "revision_requested"
                                  else "Дополните отчёт новым поставщиком и пересчитайте результат." if verdict == "revision_requested"
                                  else "Пилот согласован. Продолжайте по исходному ТЗ." if verdict=="approved"
                                  else "Результат принят." if verdict == "accepted" else "Результат отклонён по критериям покупателя.",
                                  created_at=receipt.get("_received_at") if self.public else None)
        return verdict


def judge(case, artifact, revision, order):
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

        with artifact.open("rb") as source:
            return any(node.get("sourceRef") == "Approve" and node.get("targetRef") == "End"
                       for node in parse(source).getroot().iter())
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
    def __init__(self, root, case, *, ai=False, model=None, guest=None, use_full_quota=False, _shared=None, universal=False):
        self.root, self.case = Path(root).resolve(), case
        self.store = _shared or Store(self.root / "sandbox.sqlite3", simulation=True)
        self.market = SandboxMarketplace(self.store, case, self.root)
        previous = self.store.query("SELECT case_id,ai FROM sandbox_session ORDER BY id")
        if _shared:
            previous = [row for row in previous if row["case_id"] == case.id]
        elif len(previous) > 1:
            raise ValueError("Используйте режим marketplace для общей выдачи")
        if previous and (previous[0]["case_id"] != case.id or previous[0]["ai"] != int(ai)):
            raise ValueError("Каталог уже содержит другой запуск")
        if not previous:
            if not self.store.query("SELECT 1 FROM sandbox_session"):
                self.store.update(mode="sandbox", cold_start=True, daily_ai=1)
            self.store.write("INSERT INTO sandbox_session VALUES(NULL,?,'published',1,?)", (case.id, int(ai)))
            self.store.event("published", case.title)
        self.orders = OrderExecutor(self.root / "orders", self.store)
        self.ai = ai
        self.use_full_quota = use_full_quota and case.id in TRIALS and case.id not in OFFERS
        specialist = None
        if case.id in OFFERS or self.market.public:
            from .intelligent import IntelligentOrders
            from .project_container import ContainerProject
            from .wasm import PythonGuest
            technical = case.kind == "technical_project"
            self.market.runtime = ContainerProject(IMAGE, wsl=True) if technical or universal else None
            provider = model or Codex(ROOT / "skills", timeout=540 if universal and self.market.public else 240,
                                      slot_dir=CODEX_SLOTS)
            checks = {}
            if technical and not self.market.public:
                from .sandbox_buyer_checks import vectors
                checks = {revision_id(case.id,r):list(vectors(case.id,r)) for r in (1,2)}
            specialist = IntelligentOrders(self.orders, provider, None, self.root / "tool-library",
                guest=guest or (None if technical else PythonGuest(fuel=120_000_000_000)),
                project_runtime=self.market.runtime, project_checks=checks,
                universal=universal, public_research=universal and self.market.public)
        elif case.id in TRIALS:
            from .intelligent import IntelligentOrders
            from .sandbox_verification import verify

            specialist = IntelligentOrders(self.orders, model or Codex(ROOT / "skills", timeout=240, slot_dir=CODEX_SLOTS,
                                                                       use_full_quota=self.use_full_quota,
                                                                       concurrency=self.store.settings()["max_ai_concurrency"]),
                                          lambda brief, inputs, file: verify(case.id, brief, inputs, file),
                                          self.root.parent / "tool-library", guest=guest)
        self.agency = Agency(self.store, [self.market], provider if (case.id in OFFERS or self.market.public) and ai else (Codex(ROOT / "skills") if ai and not specialist else LocalAnalyst()),
                             orders=self.orders, intelligent=specialist, ignore_daily_ai=self.use_full_quota,
                             stop_file=self.root / "stop.flag")
        if not _shared:
            self.store.recover()

    @classmethod
    def marketplace(cls, root, keys=None, *, model=None, guest=None, public_dir=None, buyer_review=None,
                    universal=False, eval_mode="COMMERCIAL_EVAL"):
        """One wallet, store, worker budget and lease. Each buyer owns its dialogue and revisions."""
        from .project_container import image_ready
        catalogue, topics, batch_hash = public_batch(public_dir, keys) if public_dir else (OFFERS, [], None)
        if public_dir and catalogue.keys() & (TRIALS.keys() | BY_ID.keys()):
            raise ValueError("Public and built-in IDs overlap")
        store = Store(Path(root).resolve() / "sandbox.sqlite3", simulation=True)
        store.write("CREATE TABLE IF NOT EXISTS sandbox_batch(id INTEGER PRIMARY KEY CHECK(id=1), cases TEXT NOT NULL)")
        batch = store.query("SELECT cases FROM sandbox_batch")
        saved = json.loads(batch[0]["cases"]) if batch else []
        execution = eval_mode=="EXECUTION_EVAL"
        if eval_mode not in {"COMMERCIAL_EVAL","EXECUTION_EVAL"}:
            raise ValueError("Unknown evaluation mode")
        if execution and (not universal or not public_dir or not keys or len(keys)!=1 or
                          keys[0] not in catalogue or not catalogue[keys[0]].pilot_rows):
            raise ValueError("Execution evaluation requires one explicitly selected public pilot")
        if batch and execution != bool(store.query("SELECT 1 FROM events WHERE label='EXECUTION_EVAL'")):
            raise ValueError("Cannot change evaluation mode")
        if universal and not public_dir:
            raise ValueError("Universal marketplace requires cleared public materials")
        if batch and universal != bool(store.query("SELECT 1 FROM events WHERE label='universal_market'")):
            raise ValueError("Cannot change executor during a trial")
        keys = list(keys if keys is not None else saved or catalogue)
        if not keys or len(set(keys)) != len(keys) or not set(keys) <= catalogue.keys() or (batch and keys != saved):
            raise ValueError("Состав покупателей должен совпадать с сохранённым запуском")
        if store.query("SELECT name FROM sqlite_master WHERE name='sandbox_session'"):
            existing = store.query("SELECT case_id,ai FROM sandbox_session")
            if any(not row["ai"] or row["case_id"] not in keys for row in existing):
                raise ValueError("Запуск содержит другого покупателя или режим")
        if batch and public_dir and not store.query(
                "SELECT 1 FROM events WHERE label='public_batch' AND info=?", (batch_hash,)):
            raise ValueError("Public catalogue changed since this run started")
        if not batch:
            with store.connection(immediate=True) as db:
                db.execute("INSERT INTO sandbox_batch VALUES(1,?)", (json.dumps(keys),))
                if universal:
                    db.execute("INSERT INTO events(label,info,created_at) VALUES('universal_market','app-server',?)",(now(),))
                if execution:
                    db.execute("INSERT INTO events(label,info,created_at) VALUES('EXECUTION_EVAL',?,?)",(keys[0],now()))
                if public_dir:
                    db.execute("INSERT INTO events(label,info,created_at) VALUES('public_batch',?,?)", (batch_hash, now()))
                    db.execute("UPDATE settings SET value=? WHERE key='scout_topics'", (json.dumps(topics),))
        store.recover()
        runs = {}
        for key in keys:
            run = cls(root, catalogue[key], ai=True, model=model, guest=guest, _shared=store, universal=universal)
            run.market.buyer_review = buyer_review
            run.execution_eval = execution
            model = run.agency.codex
            guest = run.agency.intelligent.guest or guest
            runs[key] = run
        first = runs[keys[0]]
        clients = {k: v.market for k, v in runs.items()}
        ready = isinstance(model, Codex) and any(c.runtime is not None for c in clients.values()) and image_ready()
        for run in runs.values():
            run.market.clients = clients
            run.agency.container_ready = ready
            run.agency.research_seeds = getattr(run.case,'sources',())
            run.agency.reuse_assessments = callable(getattr(model, "analysis_version", None))
            run.agency.market_guest = guest
        first.buyers = runs
        if public_dir:
            return first
        if not store.query("SELECT 1 FROM events WHERE label='proposal_first_v3'"):
            # Re-open only the old, unsubmitted, single-session analysis checkpoint.
            store.write("""UPDATE sandbox_session SET stage='published' WHERE stage='analysis_blocked'
                         AND NOT EXISTS(SELECT 1 FROM sandbox_receipts r WHERE r.project_id=sandbox_session.case_id)
                         AND NOT EXISTS(SELECT 1 FROM offers o WHERE o.project_id=sandbox_session.case_id
                                        AND attempted_at IS NOT NULL)""")
            store.event("proposal_first_v3", "Пересмотр только неотправленных предложений после смены правил")
        # An outstanding question gets one additional source-backed response.
        store.write("""UPDATE sandbox_session SET stage='awaiting_sample'
                     WHERE stage='terms_unresolved' AND revision=1
                     AND EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key=case_id||'/unresolved-1')
                     AND NOT EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key IN (case_id||'/sample',case_id||'/workbook'))""")
        store.write("""UPDATE sandbox_session SET stage='revision_requested'
                     WHERE stage='terms_unresolved'
                     AND EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key=case_id||'/unresolved-'||(revision+1))
                     AND NOT EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key=case_id||'/revision-details-'||(revision+1))
                     AND EXISTS(SELECT 1 FROM sandbox_deliveries d WHERE d.case_id=sandbox_session.case_id
                                AND d.revision=sandbox_session.revision AND verdict='revision_requested')""")
        # A former sample-only negotiation can now use the full attached workbook.
        store.write("""UPDATE sandbox_session SET stage='awaiting_sample'
                     WHERE stage='terms_unresolved' AND revision=1
                     AND EXISTS(SELECT 1 FROM sandbox_dialog s JOIN messages m ON m.id=s.message_id
                         WHERE s.event_key=case_id||'/sample' AND lower(m.body) LIKE '%.xlsx%')
                     AND NOT EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key=case_id||'/workbook')""")
        # One stronger conflict review when the first pass still disputes the source evidence.
        store.write("""UPDATE sandbox_session SET stage='awaiting_sample'
                     WHERE stage='terms_unresolved' AND revision=1
                     AND EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key=case_id||'/unresolved-1/workbook')
                     AND NOT EXISTS(SELECT 1 FROM sandbox_dialog WHERE event_key=case_id||'/unresolved-1/workbook/review')
                     AND NOT EXISTS(SELECT 1 FROM sandbox_agreements a WHERE a.case_id=sandbox_session.case_id)""")
        # Re-evaluate cached artifacts once after a change to the evidence contract.
        for key, run in runs.items():
            state = run.market.state()
            if state["stage"] != "needs_review" or run.case.kind != "intelligent":
                continue
            oid = revision_id(key, state["revision"])
            event = f"runtime-evidence-v4/{oid}"
            if store.query("SELECT 1 FROM events WHERE label=?", (event,)):
                continue
            if store.query("SELECT 1 FROM sandbox_deliveries WHERE case_id=? AND revision=?", (key,state["revision"])):
                continue
            old = run.orders.workspace(oid) / "qa/evidence-v1.json"
            if old.is_file():
                audit = json.loads(old.read_text(encoding="utf8")).get("comparisons", {})
                if (isinstance(audit,dict) and "full_independent_recalculation" in audit
                        and ("ast_operations" not in audit or
                             state["revision"]==2 and "previous_delivery" not in audit)):
                    marker = f"workbook-history-v5/{oid}"
                    if not store.query("SELECT 1 FROM events WHERE label=?", (marker,)) and run.agency.enqueue_order(oid):
                        run.market.change("queued", "Проверка реализации по хешу исполнения и структуре XLSX")
                        store.event(marker, "Восстановление проверки данных без повторной передачи")
                    continue
            if store.query("""SELECT 1 FROM agent_tasks WHERE order_id=? AND role='Data'
                          AND state='failed' AND error='Недопустимое количество строк'""", (oid,)):
                marker = f"workbook-cell-budget-v1/{oid}"
                if not store.query("SELECT 1 FROM events WHERE label=?", (marker,)) and run.agency.enqueue_order(oid):
                    run.market.change("queued", "Повторный запуск сохранённого скрипта с бюджетом ячеек")
                    store.event(marker, "Восстановление без повторного отклика и изменения исходного ТЗ")
                continue
            previous = store.query("""SELECT output FROM agent_tasks WHERE order_id=? AND role='QA'
                                    AND state='done' ORDER BY attempt DESC LIMIT 1""", (oid,))
            if not previous or json.loads(previous[0]["output"]).get("passed") is not False:
                continue
            evidence = run.orders.workspace(oid) / "qa/evidence-v1.json"
            if evidence.exists() and "execution" in json.loads(evidence.read_text(encoding="utf8")):
                continue
            if run.agency.enqueue_order(oid):
                run.market.change("queued", "Повторная независимая проверка с полными доказательствами")
                store.event(event, "Старые отрицательные вердикты сохранены в журнале DAG")
        return first

    async def wait_for_quota(self):
        while True:
            cfg = self.store.settings()
            if self.agency.stopped() or cfg["halted"]:
                return False
            if cfg["ai_paused_until"] <= now():
                return True
            if cfg["paused"] or cfg["draining"]:
                return False
            delay = (datetime.fromisoformat(cfg["ai_paused_until"]) - datetime.now(timezone.utc)).total_seconds()
            await asyncio.sleep(min(5, max(0.001, delay)))

    async def run_market(self, *, steps=60, on_progress=None, wait_quota=True, pilot_only=False, assess_only=False):
        if isinstance(self.agency.codex,Codex):
            async with self.agency.codex.probe_scope():
                return await self._run_market(steps,on_progress,wait_quota,pilot_only,assess_only)
        return await self._run_market(steps,on_progress,wait_quota,pilot_only,assess_only)

    async def _run_market(self,steps,on_progress,wait_quota,pilot_only,assess_only):
        db, agency = self.store, self.agency
        def states():
            return {r["case_id"]: r["stage"] for r in db.query("SELECT case_id,stage FROM sandbox_session")}
        def blocked():
            cfg = db.settings()
            return agency.stopped() or any(cfg[k] for k in ("paused", "halted", "draining"))
        def quota_paused():
            return db.settings()["ai_paused_until"] > now()
        waiting = False
        while steps > 0:
            before = states()
            if getattr(self,"execution_eval",False):
                if blocked() or self.store.settings()["mode"]!="sandbox" or quota_paused():
                    break
                stage = before[self.case.id]
                if stage == "published":
                    await self.prepare_execution()
                elif stage in {"queued","waiting_quota"}:
                    if self.market.state()["revision"]!=0 or not self.public_event("execution-authorized"):
                        raise OrderError("Execution evaluation requires the authorized pilot")
                    await self.step()
                else:
                    break
                steps -= 1
                if before == states():
                    break
                continue
            if pilot_only and any(run.public_event("submitted-0") for run in self.buyers.values()):
                break
            if all(v in TERMINAL for v in before.values()):
                break
            if blocked():
                break
            steps -= 1
            if "waiting_connects" in before.values() and self.market.free_connects():
                db.write("UPDATE sandbox_session SET stage='analyzing' WHERE stage='waiting_connects'")
                continue
            if "published" in before.values() and not quota_paused():
                with self.orders.role("Scout", "marketplace"):
                    await agency.scan()
                if not agency._available_jobs():
                    waiting = True
                    break
                with self.orders.role("CEO", "marketplace"):
                    agency.schedule_analysis()
                db.write("UPDATE sandbox_session SET stage='analyzing' WHERE stage='published'")
            elif not quota_paused() and db.query("SELECT 1 FROM tasks WHERE kind='analyze' AND state IN ('pending','running','held')"):
                with self.orders.role("Analyst", "marketplace"):
                    progressed = await agency.process_one({"analyze"})
                if db.settings()["ai_paused_until"] > now():
                    steps += 1
                    continue
                if not progressed:
                    waiting = not agency._available_jobs()
                    break
                continue
            else:
                if assess_only:
                    break
                await agency.reconcile()
                for key, run in self.buyers.items():
                    if before[key] == "analyzing" and await run.market.reconcile(key):
                        run.market.change("proposal_received", "Квитанция подтверждена")
                def engaged(stage):
                    return stage not in TERMINAL and stage not in {"analyzing","waiting_connects","awaiting_sample","awaiting_review"}
                active = [stage for stage in states().values() if engaged(stage)]
                slots = db.active_limit(db.settings()) - len(active)
                for _ in range(max(0, slots)):
                    if blocked() or not self.market.free_connects():
                        break
                    with self.orders.role("Sales", "marketplace"):
                        if not await agency.send_one():
                            break
                if not blocked():
                    for key, stage in states().items():
                        if stage in {"awaiting_sample","awaiting_review"} and sum(map(engaged,states().values())) >= db.active_limit(db.settings()):
                            continue
                        if stage not in TERMINAL and stage not in {"analyzing","waiting_connects"}:
                            try:
                                await self.buyers[key].step()
                            except (OrderError, PlatformError, CodexError, ValueError, OSError) as exc:
                                self.buyers[key].market.change("needs_review", f"{key}: {type(exc).__name__}: {str(exc)[:180]}")
                            if blocked():
                                break
                if not blocked() and not self.market.free_connects():
                    db.write("""UPDATE sandbox_session SET stage='waiting_connects'
                                WHERE stage='analyzing' AND case_id IN (SELECT project_id FROM offers WHERE status='draft')""")
                if not blocked() and not quota_paused():
                    db.write("""UPDATE sandbox_session SET stage='needs_review' WHERE stage='analyzing'
                                 AND (SELECT json_extract(a.result,'$.decision') FROM project_analysis a
                                      WHERE a.platform='sandbox' AND a.project_id=sandbox_session.case_id
                                      ORDER BY a.created_at DESC LIMIT 1)='REVIEW'
                                 AND NOT EXISTS(SELECT 1 FROM sandbox_receipts r WHERE r.project_id=sandbox_session.case_id)""")
                    db.write("""UPDATE sandbox_session SET stage='analysis_blocked' WHERE stage='analyzing'
                                AND NOT EXISTS(SELECT 1 FROM offers o WHERE o.platform='sandbox'
                                AND o.project_id=sandbox_session.case_id AND o.status IN ('sending','unknown','draft','sent'))""")

            after = states()
            if on_progress:
                await on_progress(after)
            if quota_paused():
                if before != after:
                    steps += 1
                    continue
                if wait_quota and await self.wait_for_quota():
                    steps += 1
                    continue
                break
            if before == after:
                break
        return {"buyers": states(), "free_connects": self.market.free_connects(),
                "waiting_quota": waiting or db.settings()["ai_paused_until"] > now(),
                "halted": agency.stopped() or db.settings()["halted"]}

    async def release_local_quota_pause(self):
        if not self.use_full_quota or self.market.state()["stage"] != "waiting_quota":
            return
        rows = self.store.query("SELECT error FROM agent_tasks WHERE order_id=? AND state='waiting_quota'", (self.case.id,))
        if not rows or any(row["error"] not in LOCAL_RESERVE_REASONS for row in rows):
            return
        quota = await self.agency.intelligent.model.quota()
        if not quota.get("quota") or quota.get("limit_reached") is not False or official_limit(quota)[0]:
            return
        with self.store.connection(immediate=True) as db:
            db.execute("UPDATE settings SET value=? WHERE key='ai_paused_until'", (json.dumps(""),))
            db.execute("UPDATE tasks SET available_at=? WHERE kind='order' AND state='pending'", (now(),))
        self.store.event("Диагностика квоты перед запуском", json.dumps(quota, ensure_ascii=False))
        self.market.change("queued", "Внутренняя пауза снята для согласованного запуска Sandbox")

    def status(self):
        state = self.market.state()
        result = self.store.query("SELECT id,status FROM orders")
        if self.case.id in OFFERS or self.market.public:
            result = [r for r in result if r["id"] == self.market.order_key(state["revision"])]
        return {"mode": "SANDBOX", "run": self.root.name, "case": self.case.id,
                "stage": state["stage"], "revision": state["revision"],
                "order": result[0]["status"] if result else None,
                "halted": self.agency.stopped() or self.store.settings()["halted"],
                "free_connects": self.market.free_connects(),
                "ai_runs": self.store.query("SELECT count(*) AS n FROM usage")[0]["n"]}

    async def clarify(self, revision):
        """Get a buyer answer and inspect the input manifest before agreeing to terms."""
        from .dag import Node
        from .assessment import PRIVATE, capabilities, resources
        from .privacy import has_credentials
        from .engine import _CONTACT
        from io import BytesIO
        from zipfile import ZipFile

        key = self.case.id
        if self.store.query("SELECT 1 FROM sandbox_agreements WHERE case_id=? AND revision=?", (key, revision)):
            return ""
        specialist = self.agency.intelligent
        def conversation():
            return self.store.query("SELECT direction,body FROM messages WHERE order_id=? ORDER BY id", (key,))
        offer = json.loads(self.store.query("SELECT proposal FROM sandbox_receipts WHERE project_id=?", (key,))[0]["proposal"])
        if revision == 1 and not self.store.query("SELECT 1 FROM sandbox_dialog WHERE event_key=?", (key+"/scope-confirmation",)):
            history = conversation()
            inquiry = await specialist.dag.execute(f"{key}/clarify", [
                Node("questions", "Negotiator", lambda _: specialist.routes.negotiate(self.case.brief,
                     [{"direction":"outbound", "body":offer["body"]}, *history]), context=history)])
            answer = inquiry["questions"]
            parts = [answer["draft_answer"].strip()]
            parts.extend(q for q in answer["questions"] if q and q not in parts[0])
            text = "\n".join(parts).strip()
            if not text or PRIVATE.search(text) or _CONTACT.search(text) or has_credentials(text):
                raise OrderError("Уточнение не прошло проверку сообщения")
            # Only customer-supplied files. No test vectors, solutions or evaluator output.
            raw = self.case.attachments if self.market.public else await asyncio.to_thread(materials, key)
            evidence = []
            for name, body in raw.items():
                record = {"file":name, "bytes":len(body)}
                if name.endswith(".zip"):
                    with ZipFile(BytesIO(body)) as archive:
                        record["paths"] = archive.namelist()[:40]
                elif name.endswith(".xlsx"):
                    from openpyxl import load_workbook
                    book = load_workbook(BytesIO(body), read_only=True)
                    try:
                        record["headers"] = {sheet.title:list(next(sheet.values)) for sheet in book}
                    finally:
                        book.close()
                elif name.endswith(".csv"):
                    record["header"] = body.split(b"\n", 1)[0].decode("utf-8-sig")[:300]
                elif name.endswith(".json"):
                    content = json.loads(body)
                    if isinstance(content,dict):
                        record["fields"] = {k:len(v) if isinstance(v,(list,dict)) else type(v).__name__
                                            for k,v in content.items()}
                evidence.append(record)
            if self.agency.stopped() or self.store.settings()["halted"]:
                return None
            with self.store.connection(immediate=True) as db:
                self.market.exchange_message(db, "questions", text, "outbound")
                scope = self.market.terms[3]
                if not self.market.public:
                    scope += f" Условия предложения подходят: {offer['price']} руб., срок {offer['days']} дн. "
                self.market.exchange_message(db, "scope-confirmation", scope + "\nМатериалы к заказу: " +
                                             json.dumps(evidence, ensure_ascii=False))
        supplement = None
        full = False
        if revision == 1 and self.store.query("SELECT 1 FROM sandbox_dialog WHERE event_key=?", (key+"/unresolved-1",)):
            supplement = await asyncio.to_thread(self.market.supplement)
            full = any(isinstance(item,dict) and item.get("attachment_received") for item in supplement.values())
            with self.store.connection(immediate=True) as db:
                self.market.exchange_message(db, "workbook" if full else "sample",
                    ("Прикладываю полный исходный файл для проверки. " if full else
                     "Прикладываю описание и образец исходных данных. ") + json.dumps(supplement, ensure_ascii=False))
        if not self.market.public and revision > 1 and self.store.query("SELECT 1 FROM sandbox_dialog WHERE event_key=?",
                                             (f"{key}/unresolved-{revision}",)):
            with self.store.connection(immediate=True) as db:
                self.market.exchange_message(db, f"revision-details-{revision}",
                    "Сохраняем прежнее поведение во всех случаях, которые явно не меняет правка. "
                    "Согласен с предложенной трактовкой технических деталей в рамках исходного ТЗ. "
                    "Если есть противоречие с ТЗ, ценой или сроком, не принимайте изменение. "
                    "Цена и срок прежние. Запрошенное изменение: " + TERMS[key][4])
            supplement = {"revision":revision, "original_terms":TERMS[key][3], "change":TERMS[key][4]}
        history = conversation()
        context = dict(brief=self.case.brief, history=history, proposal=offer, revision=revision,
                       tools=capabilities(self.agency), resources=resources(self.agency))
        suffix = ""
        if supplement:
            context["customer_sample"] = supplement
            suffix = "/workbook" if full else "/sample"
            if full:
                context["preflight"] = ("Получен и прочитан полный файл, хеш зафиксирован до исполнения. "
                    "В контексте только профиль и образец. Учитывай только применимые к этой поставке неоднозначности.")
        if full and self.store.query("SELECT 1 FROM sandbox_dialog WHERE event_key=?",
                                      (key+"/unresolved-1/workbook",)):
            suffix += "/review"
            context["conflict_review"] = True
            context["customer_scope"] = TERMS[key][3]
        decision = await specialist.dag.execute(f"{key}/terms/{revision}{suffix}", [
            Node("confirm", "Negotiator", lambda _: specialist.routes.confirm_terms(context), context=context)])
        result = decision["confirm"]
        text = result["message"].strip()
        if not text or PRIVATE.search(text) or _CONTACT.search(text) or has_credentials(text):
            raise OrderError("Ответ по условиям не прошёл проверку")
        if not result["ready"] or result["blockers"]:
            with self.store.connection(immediate=True) as db:
                self.market.exchange_message(db, f"unresolved-{revision}{suffix}", text, "outbound")
            stage = "terms_unresolved"
            if not supplement and not self.market.public:
                stage = "awaiting_sample" if revision == 1 else "revision_clarification"
            elif suffix == "/workbook":
                stage = "awaiting_review"
            self.market.change(stage, "Не согласованы условия: " + str(result["blockers"]))
            return None
        return text

    async def buyer_dialogue(self, revision):
        from .dag import Node
        key = self.case.id
        if key not in OFFERS or not self.ai or self.store.query(
                "SELECT 1 FROM sandbox_agreements WHERE case_id=? AND revision=?", (self.case.id, revision)):
            return ""
        history = self.store.query("SELECT direction,body FROM messages WHERE order_id=? ORDER BY id", (key,))
        specialist = self.agency.intelligent
        result = await specialist.dag.execute(f"{key}/terms/{revision}", [
            Node("reply", "Negotiator", lambda _: specialist.routes.negotiate(self.case.brief, history),
                 context=history)])
        return result["reply"]["draft_answer"].strip()

    def negotiate(self, revision, reply=""):
        with self.store.connection(immediate=True) as db:
            if db.execute("SELECT 1 FROM sandbox_agreements WHERE case_id=? AND revision=?", (self.case.id, revision)).fetchone():
                return True
            inbound = db.execute("""SELECT m.id,d.event_key FROM messages m LEFT JOIN sandbox_dialog d ON d.message_id=m.id
                WHERE m.order_id=? AND m.direction='inbound' ORDER BY m.id DESC LIMIT 1""", (self.case.id,)).fetchone()
            first = "scope-confirmation" if self.ai and (self.market.public or self.case.id in OFFERS) else "buyer-decision"
            known = {first, "sample", "workbook"} if revision == 1 else {f"buyer-delivery-{revision-1}", f"revision-details-{revision}", "qa-retry"}
            if not inbound or inbound["event_key"] not in {f"{self.case.id}/{k}" for k in known}:
                return False
            proposal = json.loads(db.execute("SELECT proposal FROM sandbox_receipts WHERE project_id=?",
                                            (self.case.id,)).fetchone()[0])
            db.execute("INSERT INTO sandbox_agreements VALUES(?,?,?,?,?,?)",
                       (self.case.id, revision, inbound["id"], "confirmed", proposal["price"], proposal["days"]))
            db.execute("UPDATE sandbox_receipts SET decision='accepted' WHERE project_id=?", (self.case.id,))
            if reply:
                self.market.exchange_message(db, f"reply-{revision}", reply, "outbound")
            if self.case.id in TERMS and revision == 1:
                self.market.exchange_message(db, "scope-confirmation", TERMS[self.case.id][3])
            self.market.exchange_message(db, f"agreement-{revision}",
                                         f"Принял версию {revision}. Цена и срок остаются согласованными.", "outbound")
        return True

    def settle(self):
        revision = 2 if self.case.id in OFFERS else self.market.state()["revision"]
        if revision==0 or self.market.delivery_verdict(revision) != "accepted":
            raise OrderError("Оплата возможна только после окончательной приёмки")
        proposal = json.loads(self.store.query("SELECT proposal FROM sandbox_receipts WHERE project_id=?", (self.case.id,))[0]["proposal"])
        amount = proposal["price"] * 100
        for kind, value in (("income", amount), ("commission", -(amount // 10))):
            reference = f"sandbox-{self.case.id}-{kind}"
            self.store.record_finance(self.case.id, kind, value, reference)
            recorded = self.store.query("""SELECT f.order_id,f.kind,f.amount_kopecks
                    FROM finance_refs r JOIN finance f ON f.id=r.finance_id WHERE r.ref=?""",
                    ("payment:" + reference,))
            if recorded != [{"order_id": self.case.id, "kind": kind, "amount_kopecks": value}]:
                raise OrderError("Финансовая запись не соответствует квитанции")

    def public_event(self,event):
        rows=self.store.query("""SELECT m.body,m.created_at FROM sandbox_dialog d JOIN messages m ON m.id=d.message_id
            WHERE d.event_key=? AND m.order_id=?""",(self.case.id+"/"+event,self.case.id))
        return rows[0] if rows else None

    async def agree_change(self,revision):
        from .dag import Node
        change=self.public_event(f"change-{revision}")
        if not change or self.public_event(f"confirmed-{revision}"):
            return True
        proposal=amendment(json.loads(change["body"]))
        if proposal.get("target_rows",self.case.pilot_rows or 0)<(self.case.pilot_rows or 0):
            raise OrderError("Предложенный объём меньше согласованного пилота")
        context=dict(brief=self.case.scope,proposal=proposal,revision=revision,
                     history=self.store.query("SELECT direction,body FROM messages WHERE order_id=? ORDER BY id",(self.case.id,)))
        worker=self.agency.intelligent
        key=f"{self.case.id}/change/{revision}/"+sha256(change["body"].encode()).hexdigest()
        result=await worker.dag.execute(key,[Node("decision","Negotiator",lambda _:worker.routes.confirm_terms(context),context=context)])
        decision=result["decision"]
        if not decision["ready"] or decision["blockers"]:
            self.market.change("terms_unresolved","Изменения не согласованы исполнителем")
            return False
        self.agency._check_order_io(self.market,"submit_delivery")
        with self.store.connection(immediate=True) as db:
            self.market.exchange_message(db,f"confirmed-{revision}",change["body"],"outbound")
        return True

    def resume_timed_out_pilot(self):
        if not getattr(self,"execution_eval",False) or not self.store.simulation or not self.market.public:
            raise OrderError("Only a public execution pilot may resume")
        state = self.market.state()
        if state["stage"]!="needs_review" or state["revision"]!=0 or self.agency.stopped():
            raise OrderError("Pilot unavailable for retry")
        if not self.agency.container_ready or self.store.settings()["mode"]!="sandbox":
            raise OrderError("Execution environment not ready")
        oid = self.market.order_key(0)
        failed = self.store.query("""SELECT id,state,error,started_at,ended_at FROM dag_runs
            WHERE workflow LIKE ? ORDER BY rowid DESC LIMIT 1""",(oid+"/universal/%",))
        if not failed or failed[0]["state"]!="failed" or failed[0]["error"]:
            raise OrderError("No interrupted Developer turn")
        last = self.store.query("""SELECT state,started_at,ended_at FROM codex_runs
            WHERE task_run=? AND state='interrupted' ORDER BY rowid DESC LIMIT 1""",(failed[0]["id"],))
        if not last or last[0]["state"]!="interrupted" or not last[0]["ended_at"]:
            raise OrderError("Missing interrupted turn")
        elapsed = (datetime.fromisoformat(last[0]["ended_at"])-datetime.fromisoformat(last[0]["started_at"])).total_seconds()
        if elapsed<235 or self.store.query("SELECT 1 FROM events WHERE label='pilot_timeout_retry'"):
            raise OrderError("No eligible timeout or retry already used")
        if self.store.query("SELECT 1 FROM sandbox_deliveries") or not self.public_event("execution-authorized"):
            raise OrderError("Pilot no longer pending")
        if not self.agency.enqueue_order(oid):
            raise OrderError("Pilot queue unavailable")
        self.store.event("pilot_timeout_retry",oid)
        self.market.change("queued","Продолжение пилота после таймаута Developer",revision=0)

    async def prepare_execution(self):
        from .engine import eligible
        from .privacy import has_credentials
        from .assessment import unsupported_stack
        case = self.case
        if not self.store.simulation or not self.market.public or not self.agency.intelligent.universal:
            raise OrderError("Public Sandbox only")
        card = await self.market.detail(case.id)
        ok, reason = eligible(card,self.store.settings())
        from .engine import _EXCLUDED
        if (not ok or _EXCLUDED.search(case.scope) or has_credentials(case.scope)
                or unsupported_stack(case.scope) or not self.public_spec()):
            self.market.change("needs_review",reason or "Unsupported or unavailable execution environment")
            return
        if self.store.control_paused("role","Project Manager") or self.store.control_paused("role","CEO"):
            return
        if not self.agency.container_ready or self.agency.stopped():
            return
        with self.store.connection(immediate=True) as db:
            self.market.exchange_message(db,"execution-authorized",case.scope)
        await self.input(0)
        oid = self.market.order_key(0)
        if not self.store.query("SELECT 1 FROM tasks WHERE kind='order' AND json_extract(payload,'$.order_id')=?",(oid,)):
            if not self.agency.enqueue_order(oid):
                return
        self.market.change("queued","Технический пилот по разрешению владельца",revision=0)

    def public_schedule(self,revision,spec):
        key=self.case.id
        if getattr(self,"execution_eval",False):
            if revision!=0:
                raise OrderError("Only the pilot is authorized")
            agreement = {"days":self.case.days}
            start=datetime.fromisoformat(self.public_event("execution-authorized")["created_at"])
        else:
            agreement=self.store.query("SELECT days FROM sandbox_agreements WHERE case_id=? AND revision=1",(key,))[0]
            start=datetime.fromisoformat(self.public_event("agreement-1")["created_at"])
        hours=agreement["days"]*24
        if self.case.total_hours:
            hours=min(hours,self.case.total_hours)
        if revision==0 and self.case.pilot_hours:
            hours=min(hours,self.case.pilot_hours)
        due=start+timedelta(hours=hours)
        target=self.case.pilot_rows if revision==0 else self.case.target_rows
        if revision and self.case.pilot and self.case.exclude_wait:
            sent=datetime.fromisoformat(self.public_event("submitted-0")["created_at"])
            answer=datetime.fromisoformat(self.public_event("buyer-delivery-0")["created_at"])
            if not start<=sent<=answer:
                raise OrderError("Некорректный интервал ожидания")
            due+=answer-sent
            spec["paused_interval"]=[sent.isoformat(),answer.isoformat()]
        extra=""
        for version in range(1,revision+1):
            if version>1 and self.case.revision_hours:
                answer=datetime.fromisoformat(self.public_event(f"buyer-delivery-{version-1}")["created_at"])
                due=answer+timedelta(hours=self.case.revision_hours)
            change=self.public_event(f"change-{version}")
            if change:
                agreed=self.public_event(f"confirmed-{version}")
                if not agreed or agreed["body"]!=change["body"]:
                    raise OrderError("Нет подтверждения изменения условий")
                terms=amendment(json.loads(agreed["body"]))
                target=terms.get("target_rows",target)
                if "deadline" in terms:
                    due=datetime.fromisoformat(terms["deadline"])
                extra+=f"\nПисьменно согласованное изменение v{version} (приоритет над прежними условиями): "+change["body"]
        spec["deadline"]=due.isoformat()
        if target and (spec.get("source_batch") or spec.get("runtime")=="universal"):
            spec["target_rows"]=target
            extra+=f"\nСогласованный объём этого этапа: {target} строк данных."
        return extra

    def public_spec(self):
        from .assessment import execution_spec
        return execution_spec(self.agency, self.case.title + " " + self.case.scope, [n for n in self.case.attachments if n != "ТЗ.pdf"])

    async def input(self, revision):
        if self.market.public and not self.market.phase_allowed(revision):
            raise OrderError("Нужны подтверждённые условия правки покупателя")
        if self.market.public or self.case.id in OFFERS:
            key = self.case.id
            oid = self.market.order_key(revision)
            terms = self.market.terms
            scope = self.case.brief + "\n" + terms[3] + ("\n" + terms[4] if revision == 2 and not self.market.public else "")
            if revision>1 and self.market.public:
                for version in range(1,revision):
                    row=self.store.query("""SELECT body FROM sandbox_dialog d JOIN messages m ON d.message_id=m.id
                        WHERE m.order_id=? AND d.event_key=? AND m.direction='inbound'""",(key,f"{key}/buyer-delivery-{version}"))
                    if len(row)!=1 or self.market.delivery_verdict(version)!="revision_requested":
                        raise OrderError("Не подтверждена история правок")
                    scope+=f"\nПравка к версии {version}: "+row[0]["body"]
            elif revision > 1:
                agreed = self.store.query("""SELECT body FROM sandbox_dialog d JOIN messages m ON m.id=d.message_id
                    WHERE m.order_id=? AND d.event_key IN (?,?) ORDER BY m.id""",
                    (key, f"{key}/unresolved-{revision}", f"{key}/revision-details-{revision}"))
                if len(agreed) == 2:
                    scope += "\nУточнение исполнителя: " + agreed[0]["body"] + "\nОтвет покупателя: " + agreed[1]["body"]
            if revision == 2 and not self.store.query(
                    "SELECT 1 FROM sandbox_deliveries WHERE case_id=? AND revision=1 AND verdict='revision_requested'", (self.case.id,)):
                raise OrderError("Уточнение второй версии ещё не получено")
            filename = {"29":"stock.xlsx","30":"transactions.csv","31":"directory.json"}.get(key,"project.zip")
            if self.market.public:
                spec = self.public_spec()
                if not spec:
                    raise OrderError("Нет подтверждённого маршрута для исходных материалов")
                spec["revision"] = revision
                if revision==0:
                    scope += "\nСейчас выполнить только согласованный промежуточный этап: "+self.case.pilot
                elif self.case.pilot or revision>1:
                    if revision>1:
                        scope+="\nИсправьте предыдущую версию с учётом согласованных правок. Не теряйте исходные требования."
                    else:
                        scope += "\nПилот согласован. Завершить исходное ТЗ полностью. Пилот: "+self.case.pilot
                    if spec.get("web") or spec.get("kind")=="intelligent" or spec.get("deliverable"):
                        prior = self.store.query("SELECT name,digest FROM sandbox_deliveries WHERE case_id=? AND revision=?",(key,revision-1))[0]
                        passed_name = "approved"+Path(prior["name"]).suffix
                        if passed_name.casefold() in {n.casefold() for n in self.case.attachments}:
                            raise OrderError("Конфликт имени пилота")
                        spec["approved"] = [passed_name,prior["digest"]]
                        if not spec.get("web"):
                            spec["attachments"].append(passed_name)
            else:
                spec = dict(kind=self.case.kind, attachments=[filename], revision=revision)
            saved = self.store.query("SELECT deadline FROM orders WHERE id=?", (oid,))
            if self.market.public:
                scope+=self.public_schedule(revision,spec)
            elif revision in (0,1):
                if saved:
                    spec["deadline"] = saved[0]["deadline"]
                else:
                    agreement = self.store.query("SELECT days FROM sandbox_agreements WHERE case_id=? AND revision=1", (key,))[0]
                    agreed_at = self.store.query("""SELECT m.created_at FROM sandbox_dialog d JOIN messages m ON m.id=d.message_id
                                                WHERE d.event_key=?""", (key+"/agreement-1",))[0]["created_at"]
                    hours = agreement["days"]*24
                    spec["deadline"] = (datetime.fromisoformat(agreed_at)+timedelta(hours=hours)).isoformat()
            else:
                spec["deadline"] = self.store.query("SELECT deadline FROM orders WHERE id=?", (key,))[0]["deadline"]
            directory = self.orders.workspace(oid)
            if saved:
                task_path = self.orders.confined(directory / "task.md", directory)
                spec_path = self.orders.confined(directory / "requirements.json", directory)
                recorded = json.loads(spec_path.read_text(encoding="utf8"))
            if spec.get("kind")=="technical_project" and (not saved or "negotiation" in recorded):
                receipts=self.store.query("SELECT proposal FROM sandbox_receipts WHERE project_id=?",(key,))
                confirmation = None
                if getattr(self,"execution_eval",False) and revision==0:
                    confirmation = {"type":"owner_trial","buyer":False}
                elif self.store.query("SELECT 1 FROM sqlite_master WHERE name='sandbox_agreements'"):
                    bound = self.store.query("""SELECT m.id,m.body,a.price_rubles,a.days FROM sandbox_agreements a
                        JOIN messages m ON a.inbound_id=m.id AND m.order_id=a.case_id
                        WHERE a.case_id=? AND a.revision=? AND a.outcome='confirmed' AND m.direction='inbound'""",
                        (key,max(1,revision)))
                    if bound:
                        confirmation = bound[0]
                spec["negotiation"] = dict(original=self.case.brief, revision=revision, confirmation=confirmation,
                    proposal=json.loads(receipts[0]["proposal"]) if receipts else None,
                    confirmed_scope=scope, materials=sorted(self.case.attachments if self.market.public else spec.get("attachments",[])))
            if not saved:
                self.orders.create(oid, scope, spec, replaces=self.market.order_key(revision-1) if revision>1 else None, resume=True)
            else:
                if task_path.read_text(encoding="utf8") != scope or recorded != spec:
                    raise OrderError("Изменилось ТЗ текущей версии")
            if spec.get("approved"):
                name, checksum = spec["approved"]
                target = self.orders.confined(directory/"input"/name,directory/"input")
                if not target.exists():
                    publish(target,(self.root/"buyer"/prior["name"]).read_bytes())
                if digest(target)!=checksum:
                    raise OrderError("Изменился согласованный пилот")
            for filename in (self.case.attachments if self.market.public else spec["attachments"]):
                target=self.orders.confined(directory/"input"/filename,directory/"input")
                if not target.exists():
                    if getattr(self,"execution_eval",False):
                        publish(target,self.case.attachments[filename])
                    else:
                        await self.agency.receive_order_attachment(self.market, oid, filename, revision)
                if self.market.public and digest(target)!=sha256(self.case.attachments[filename]).hexdigest():
                    raise OrderError("Изменились исходные вложения")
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
        cfg = self.store.settings()
        if (stage in TERMINAL or self.agency.stopped() or cfg["halted"] or cfg["draining"]
                or (cfg["paused"] and stage != "offer_uncertain")):
            return
        quota_paused = self.ai and cfg["ai_paused_until"] > now()
        if stage == "published":
            if quota_paused:
                return
            with self.orders.role("Scout", self.case.id):
                if scenario == "incomplete":
                    await self.agency.scan()
                    self.market.message("Уточнение: один лист, удаление дублей и пробелов. Исходная книга доступна.")
                    self.store.event("clarified", "Переговорщик получил дополнение к ТЗ")
                await self.agency.scan()
            if self.ai and not self.agency._available_jobs():
                return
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
            if stage == "offer_uncertain" or quota_paused:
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
                self.store.event("waiting_quota", "Оценка остаётся в очереди до доступности квоты")
                return
            if self.store.query("SELECT 1 FROM tasks WHERE kind='analyze' AND state IN ('pending','running','held')"):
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
        elif stage in {"revision_clarification", "awaiting_sample", "awaiting_review", "negotiating", "awarded", "revision_requested"}:
            if stage in {"revision_requested", "revision_clarification"}:
                revision += 1
            if quota_paused and not self.store.query(
                    "SELECT 1 FROM sandbox_agreements WHERE case_id=? AND revision=?", (self.case.id, revision)):
                return
            with self.orders.role("Negotiator", self.case.id):
                try:
                    if self.ai and (self.case.id in OFFERS or self.market.public):
                        if self.market.public and not await self.agree_change(revision):
                            return
                        reply = await self.clarify(revision)
                        if reply is None:
                            return
                    else:
                        reply = await self.buyer_dialogue(revision)
                except CodexLimitError as exc:
                    self.agency.defer_quota(exc)
                    self.store.event("waiting_quota", "Переговоры ожидают доступной квоты")
                    return
                if self.agency.stopped() or self.store.settings()["halted"]:
                    return
                if self.market.public:
                    if not self.public_spec():
                        self.market.change("needs_review", "Нет подтверждённого маршрута для исходных материалов")
                        return
                    if not self.market.buyer_review:
                        self.market.change("needs_review", "Не подключена независимая покупательская приёмка")
                        return
                if not self.negotiate(revision, reply):
                    self.market.change("needs_review", "Неподтверждённое сообщение. Условия не изменены")
                    return
            with self.orders.role("Project Manager", self.case.id):
                self.store.mark_scout_stage(self.market.name, self.case.id, "ordered", "Согласованы условия заказа")
                if self.market.public and self.case.pilot and self.market.delivery_verdict(0) is None:
                    revision = 0
                await self.input(revision)
                oid = self.market.order_key(revision)
                if self.market.public:
                    from .orders import overdue
                    row = self.store.query("SELECT deadline FROM orders WHERE id=?", (oid,))[0]
                    if overdue(row):
                        self.store.write("UPDATE orders SET status='expired',updated_at=? WHERE id=?",(now(),oid))
                        self.market.change("expired","Истёк согласованный срок",revision=revision)
                        return
                if not self.store.query("SELECT 1 FROM orders WHERE id=?", (oid,)):
                    raise OrderError("Рабочая папка не имеет сохранённой записи заказа")
                # Commercial revisions have distinct order IDs; a committed task survives restart.
                exists = (self.market.public or self.case.id in OFFERS) and self.store.query(
                    "SELECT 1 FROM tasks WHERE kind='order' AND json_extract(payload,'$.order_id')=?", (oid,))
                if not exists and not self.agency.enqueue_order(oid):
                    return
            self.market.change("queued", "Входные данные сохранены в рабочей папке", revision=revision)
        elif stage in {"queued", "waiting_quota"}:
            if scenario == "restart" and not self.store.query("SELECT 1 FROM events WHERE label='worker_restarted'"):
                self.store.take(["order"])
                restarted = SandboxRun(self.root, self.case, ai=self.ai)
                self.store, self.market, self.orders, self.agency = restarted.store, restarted.market, restarted.orders, restarted.agency
                self.store.event("worker_restarted", "SQLite и очередь открыты заново после прерванного запуска")
            oid = self.market.order_key(revision)
            await self.agency.process_one({"order"}, order_id=oid)
            if self.store.query("""SELECT 1 FROM tasks WHERE kind='order' AND state IN ('pending','running','held')
                                AND json_extract(payload,'$.order_id')=?""", (oid,)):
                if self.store.settings()["ai_paused_until"] > now() and stage != "waiting_quota":
                    self.market.change("waiting_quota", "Исполнитель ожидает доступной квоты")
                return
            outcome = self.store.query("SELECT status FROM orders WHERE id=?", (oid,))[0]["status"]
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
        elif stage in {"qa_passed","buyer_wait"}:
            verdict = self.market.delivery_verdict(revision)
            if verdict is None and scenario == "qa_failure" and revision == 1 and not self.store.query("SELECT 1 FROM events WHERE label='qa_blocked'"):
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
            if verdict is None:
                oid = self.market.order_key(revision)
                pending = self.store.query("""SELECT m.body FROM messages m JOIN sandbox_dialog d ON d.message_id=m.id
                    WHERE d.event_key=? AND m.order_id=?""",(f"{self.case.id}/submitted-{revision}",self.case.id)) if self.market.public else []
                if pending:
                    # Submission was timely and QA-bound. Poll its receipt even after the deadline.
                    name, checksum = json.loads(pending[0]["body"])
                    saved = self.orders.confined(self.root/"buyer"/name,self.root/"buyer")
                    if digest(saved)!=checksum or not name.startswith(f"{self.case.id}-v{revision}-"):
                        raise OrderError("Повреждена ожидающая передача")
                    item = Material(name.split("-",2)[2],saved.read_bytes())
                    if item.checksum!=checksum:
                        raise OrderError("Изменился снимок передачи")
                    submitted = await self.market.submit_delivery(oid,item,revision,
                        lambda: self.agency._check_order_io(self.market,"submit_delivery"))
                else:
                    submitted = await self.agency.deliver_order(self.market, oid, revision, approved=True)
                if submitted=="buyer_wait":
                    if stage!="buyer_wait":
                        self.market.change("buyer_wait","Ожидается независимая квитанция")
                    return
                verdict = self.market.delivery_verdict(revision)
                if verdict != submitted or verdict is None:
                    raise OrderError("Передача не подтверждена квитанцией покупателя")
            cfg = self.store.settings()
            if self.agency.stopped() or any(cfg[key] for key in ("halted", "paused", "draining")):
                return
            if revision==0 and self.market.public:
                ok = verdict=="approved"
                with self.store.connection(immediate=True) as db:
                    db.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?",
                               ("delivered" if ok else "customer_rejected",now(),self.market.order_key(0)))
                    db.execute("UPDATE sandbox_session SET stage=?,revision=? WHERE case_id=?",
                               ("awarded" if ok else "customer_rejected",int(ok),self.case.id))
                return
            if verdict == "accepted":
                with self.orders.role("Finance", self.case.id):
                    self.settle()
            status = "revision_required" if verdict == "revision_requested" and (self.market.public or self.case.id in OFFERS) else verdict
            self.store.write("UPDATE orders SET status=?,updated_at=? WHERE id=?",
                             (status, now(), self.market.order_key(revision)))
            if verdict in {"accepted", "customer_rejected"}:
                self.store.mark_scout_stage(self.market.name, self.case.id, "closed", "Виртуальный заказчик завершил приёмку")
            self.market.change(verdict, "Виртуальный покупатель проверил полученный файл")
        elif stage == "qa_blocked":
            self.market.change("revision_requested", "Повторный запуск исполнителя")

    async def run(self, *, steps=30, on_progress=None, wait_quota=True):
        if not self.agency.stopped() and not self.store.settings()["halted"]:
            await self.release_local_quota_pause()
        while steps > 0:
            old = self.market.state()["stage"]
            if old in TERMINAL or self.agency.stopped() or self.store.settings()["halted"]:
                break
            steps -= 1
            await self.step()
            current = self.status()
            if on_progress and current["stage"] != old:
                await on_progress(current)
            if self.ai and self.store.settings()["ai_paused_until"] > now():
                if current["stage"] != old and current["stage"] not in TERMINAL:
                    steps += 1
                    continue
                if current["stage"] not in TERMINAL and wait_quota and await self.wait_for_quota():
                    steps += 1
                    continue
                break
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
    batch = sub.add_parser("marketplace", help="Общая выдача коммерческих проектов Sandbox")
    batch.add_argument("--id", required=True)
    batch.add_argument("--steps", type=int, default=60)
    batch.add_argument("--buyer-review",action="store_true",help="Ожидать независимые квитанции в buyer/")
    batch.add_argument("--universal",action="store_true",help="Изолированный Universal Developer с публичными материалами")
    batch.add_argument("--catalogue", type=str, help="Имя публичного каталога в work/")
    batch.add_argument("--only", nargs="+", help="Ограничить выдачу Sandbox выбранными ID")
    batch.add_argument("--pilot-only",action="store_true")
    batch.add_argument("--eval-mode",choices=["COMMERCIAL_EVAL","EXECUTION_EVAL"],default="COMMERCIAL_EVAL")
    batch.add_argument("--assess-only",action="store_true")
    batch.add_argument("--resume-timeout",action="store_true")
    batch.add_argument("--consult",action="store_true",help="Однократная консультация при неопределённой выполнимости")
    batch.add_argument("--public", action="store_true", help="Публичные объявления work/<id>/public.json до согласования")
    trial = sub.add_parser("trial", help="Запустить или продолжить незнакомый заказ в Sandbox")
    trial.add_argument("case", choices=TRIALS)
    trial.add_argument("--id", required=True)
    trial.add_argument("--steps", type=int, default=30)
    trial.add_argument("--use-full-quota", action="store_true",
                       help="Совместимость со старыми локальными паузами, официальные ограничения сохраняются")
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
        if args.command == "marketplace":
            if args.buyer_review and not args.public:
                parser.error("--buyer-review требует --public")
            catalogue = args.catalogue or name
            if not re.fullmatch(r"[A-Za-z0-9_-]+", catalogue):
                parser.error("Invalid public catalogue")
            if args.eval_mode=="EXECUTION_EVAL" and (not args.pilot_only or args.assess_only):
                parser.error("Use --pilot-only for an authorized execution evaluation")
            run = SandboxRun.marketplace(root, keys=args.only, universal=args.universal, eval_mode=args.eval_mode,
                                         public_dir=ROOT / "work" / catalogue if args.public else None,
                                         buyer_review=buyer_review(root) if args.buyer_review else None)
            if args.pilot_only and (not args.buyer_review or len(run.buyers)!=1 or not run.case.pilot):
                parser.error("Expected a single pilot with independent review")
            if args.resume_timeout:
                run.resume_timed_out_pilot()
            if args.consult and not (args.assess_only and args.universal and len(run.buyers)==1):
                parser.error("Consultation requires one public Universal assessment")
            result = asyncio.run(run.run_market(steps=args.steps,pilot_only=args.pilot_only,
                                                assess_only=args.assess_only,
                                                wait_quota=not (args.pilot_only or args.assess_only)))
            if args.consult and not result["halted"] and not result["waiting_quota"]:
                rows = run.store.query("SELECT result FROM project_analysis ORDER BY created_at DESC LIMIT 1")
                if rows and json.loads(rows[0]["result"]).get("technical",{}).get("status")=="uncertain":
                    from .universal import consult
                    try:
                        result["advice"] = asyncio.run(consult(run.agency.intelligent,run.case.brief))
                    except CodexLimitError as exc:
                        run.agency.defer_quota(exc)
                        result["waiting_quota"] = True
            print(json.dumps(result, ensure_ascii=False))
            return
        case = {**BY_ID, **TRIALS}[args.case]
        sandbox = SandboxRun(root, case, ai=True if case.id in TRIALS else args.ai,
                             use_full_quota=getattr(args, "use_full_quota", False))
        result = export_portfolio(sandbox) if args.command == "portfolio" else asyncio.run(sandbox.run(steps=args.steps))
    print(json.dumps(result, ensure_ascii=False))


def read_status(root):
    uri = (Path(root).resolve() / "sandbox.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        buyers = db.execute("SELECT case_id,stage,revision FROM sandbox_session ORDER BY id").fetchall()
        case_id, stage, revision = buyers[0]
        events = [label for label, in db.execute("SELECT label FROM events ORDER BY id") if label in TIMELINE]
    if len(buyers) > 1:
        return {"case": "marketplace", "stage": "marketplace", "events": events,
                "buyers": {key: {"stage": state, "revision": rev} for key, state, rev in buyers}}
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
    uri = (root / "sandbox.sqlite3").as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        if db.execute("SELECT 1 FROM events WHERE label='universal_market'").fetchone():
            from .trial_metrics import summarize
            mode = "EXECUTION_EVAL" if db.execute("SELECT 1 FROM events WHERE label='EXECUTION_EVAL'").fetchone() else "COMMERCIAL_EVAL"
            return {**state, "runtime":"universal", "eval_mode":mode, **summarize(db)}
        if state["case"] not in TRIALS and "buyers" not in state:
            raise ValueError("Запуск не относится к интеллектуальным заказам")
        roles = [dict(row) for row in db.execute("""SELECT role,attempt,state,model AS planned_model,effort,error,
            json_extract(input,'$.task') AS task, json_extract(input,'$.inputs.from') AS upstream,
            CASE WHEN role='QA' THEN json_extract(output,'$.defects') END AS defects FROM agent_tasks ORDER BY rowid""")]
        usage = [dict(row) for row in db.execute("""SELECT model,effort,seconds,input_tokens,output_tokens,cached_input_tokens,outcome
            FROM usage ORDER BY id""")]
        fields = "case_id," if "buyers" in state else ""
        deliveries = [dict(row) for row in db.execute(
            f"SELECT {fields}revision,name,digest,verdict FROM sandbox_deliveries ORDER BY {fields}revision")]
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
