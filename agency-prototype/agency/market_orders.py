"""Platform order intake and approved operation boundary for the shared executor."""
from dataclasses import asdict
import hashlib
import json

from .approvals import Actions
from .orders import digest
from .platform import MarketplaceAttachment, MarketplaceRef, PlatformError, drain_thread
from .store import now


CAPABILITIES = {"message": "send_order_message", "delivery": "deliver_order_file", "download": "download_order_attachment"}
TABLES = """
CREATE TABLE IF NOT EXISTS market_records (
 platform TEXT NOT NULL, kind TEXT NOT NULL, remote_id TEXT NOT NULL, path TEXT NOT NULL, title TEXT NOT NULL,
 status TEXT NOT NULL, changed_at TEXT NOT NULL, local_order TEXT UNIQUE, brief TEXT, attachments TEXT,
 PRIMARY KEY(platform,kind,remote_id)
);
CREATE TABLE IF NOT EXISTS market_messages (
 platform TEXT NOT NULL, kind TEXT NOT NULL, remote_id TEXT NOT NULL, message_id TEXT NOT NULL,
 direction TEXT NOT NULL, body TEXT NOT NULL, observed_at TEXT NOT NULL,
 PRIMARY KEY(platform,kind,remote_id,message_id)
);
CREATE TABLE IF NOT EXISTS market_order_revisions (
 platform TEXT, remote_id TEXT, revision TEXT NOT NULL, local_order TEXT NOT NULL,
 PRIMARY KEY(platform,remote_id,revision)
);
CREATE TABLE IF NOT EXISTS market_negotiations (
 platform TEXT, remote_id TEXT, message_id TEXT, action_id TEXT NOT NULL,
 PRIMARY KEY(platform,remote_id,message_id)
);
CREATE TABLE IF NOT EXISTS market_previews (
 platform TEXT NOT NULL, position INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, observed_at TEXT NOT NULL,
 PRIMARY KEY(platform,position)
);
"""


class MarketOrders:
    def __init__(self, agency):
        self.agency = agency
        self.store = agency.store
        self.actions = Actions(self.store)
        with self.store.connection() as db:
            db.executescript(TABLES)

    def record(self, platform, kind, key):
        rows = self.store.query("SELECT * FROM market_records WHERE platform=? AND kind=? AND remote_id=?",
                                (platform, kind, key))
        if not rows:
            raise PlatformError("Сначала требуется подтверждённая локальная запись заказа или диалога")
        return rows[0]

    @staticmethod
    def ref(row):
        return MarketplaceRef(row["remote_id"], row["path"], row["title"], row["status"])

    def register_reference(self, platform, kind, ref):
        self.store.write("""INSERT OR IGNORE INTO market_records(platform,kind,remote_id,path,title,status,changed_at)
            VALUES(?,?,?,?,?,?,?)""", (platform, kind, ref.key, ref.path, ref.title, "owner_reference", now()))
        saved = self.record(platform, kind, ref.key)
        if saved["path"] != ref.path:
            raise PlatformError("Этот идентификатор уже связан с другим адресом; требуется ручная сверка")
        return saved["remote_id"]

    async def refresh(self, platform, kind):
        method = {"order": "list_orders", "thread": "inbox"}[kind]
        adapter = self.agency.platforms[platform]
        async with self.agency._platform_io:
            self.agency._check_order_io(adapter, method)
            records = await getattr(adapter, method)()
        with self.store.connection(immediate=True) as db:
            db.executemany("""INSERT INTO market_records(platform,kind,remote_id,path,title,status,changed_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(platform,kind,remote_id) DO UPDATE SET
                path=excluded.path,title=excluded.title,status=coalesce(nullif(excluded.status,''),market_records.status)
                WHERE market_records.path<>excluded.path OR market_records.title<>excluded.title OR
                      (excluded.status<>'' AND market_records.status<>excluded.status)""",
                ((platform, kind, ref.key, ref.path, ref.title, ref.status, now()) for ref in records))
        return len(records)

    async def refresh_previews(self, platform):
        adapter = self.agency.platforms[platform]
        async with self.agency._platform_io:
            self.agency._check_order_io(adapter, "inbox_previews")
            records = await adapter.inbox_previews()
        with self.store.connection(immediate=True) as db:
            db.execute("DELETE FROM market_previews WHERE platform=?", (platform,))
            db.executemany("INSERT INTO market_previews VALUES(?,?,?,?,?)",
                           ((platform, i, row.title, row.text, now()) for i, row in enumerate(records)))
        return len(records)

    async def refresh_details(self, platform, kind, key):
        row = self.record(platform, kind, key)
        method = {"order": "read_order", "thread": "read_conversation"}[kind]
        adapter = self.agency.platforms[platform]
        async with self.agency._platform_io:
            self.agency._check_order_io(adapter, method)
            details = await getattr(adapter, method)(self.ref(row))
        if details.ref.key != row["remote_id"] or details.ref.path != row["path"]:
            raise PlatformError("Адаптер вернул содержимое другого заказа или диалога")
        stamp = now()
        with self.store.connection(immediate=True) as db:
            db.execute("""UPDATE market_records SET brief=?,attachments=?,changed_at=?,status=coalesce(?,status)
                WHERE platform=? AND kind=? AND remote_id=?""",
                       (details.brief, json.dumps([asdict(item) for item in details.attachments], ensure_ascii=False),
                        stamp, details.observed_state, platform, kind, key))
            for message in details.messages:
                inserted = db.execute("INSERT OR IGNORE INTO market_messages VALUES(?,?,?,?,?,?,?)",
                                      (platform, kind, key, message.key, message.direction, message.body, stamp)).rowcount
                if inserted and row["local_order"]:
                    db.execute("INSERT INTO messages(order_id,direction,body,created_at) VALUES(?,?,?,?)",
                               (row["local_order"], message.direction, message.body, stamp))
        if kind == "thread" and details.source_project and any(m.direction == "inbound" for m in details.messages):
            self.store.mark_scout_stage(platform, details.source_project, "responded")
        if kind == "order" and details.source_project:
            self.store.mark_scout_stage(platform, details.source_project, "ordered")
            if details.observed_state in {"accepted", "closed", "cancelled"}:
                self.store.mark_scout_stage(platform, details.source_project, "closed")
        if (platform == "kwork" and kind == "order" and not self.store.simulation
                and (details.observed_state is not None or details.finance)):
            self.store.observe_market_finance(platform, key, expected=details.expected_kopecks, events=details.finance,
                                              unpaid=details.observed_state in {"active", "submitted", "changes_requested"})
        return details

    async def advance(self, platform, key):
        """Advance a confirmed order up to its next local stage or approved-operation boundary."""
        details = await self.refresh_details(platform, "order", key)
        row = self.record(platform, "order", key)
        state = row["status"]
        if state in {"accepted", "closed", "cancelled"} and row["local_order"]:
            self.store.write("UPDATE orders SET status=?,updated_at=? WHERE id=?", (state, now(), row["local_order"]))
        if state in {"submitted", "accepted", "closed", "cancelled"}:
            return {"state": state, "order": row["local_order"]}
        if state == "changes_requested":
            if self.store.settings()["mode"] != "full_auto" or not (details.revision and row["local_order"]):
                return {"state": "revision_review", "order": row["local_order"]}
            if not await self._bind_revision(platform, key, row, details):
                return {"state": "revision_review", "order": row["local_order"]}
            row = self.record(platform, "order", key)
        if state not in {"active", "changes_requested"} or not row["brief"]:
            return {"state": "unverified_order", "order": row["local_order"]}
        attachments = json.loads(row["attachments"] or "[]")
        if not row["local_order"]:
            # Determine local execution only for the existing, verifiable single-file routes.
            brief = row["brief"].casefold()
            filename = attachments[0]["name"] if len(attachments) == 1 else ""
            kind = None
            if filename.lower().endswith(".xlsx") and ("дубл" in brief or "пробел" in brief):
                kind = "clean_excel"
            elif filename.lower().endswith(".csv") and "продаж" in brief and ("свод" in brief or "итог" in brief):
                kind = "sales_summary"
            if not kind:
                return {"state": "scope_review", "order": None}
            local = await self.import_order(platform, key, {"kind": kind, "source": filename})
            row = self.record(platform, "order", key)
        else:
            local = row["local_order"]
        order = self.store.query("SELECT status FROM orders WHERE id=?", (local,))[0]["status"]
        if order in {"qa_passed", "ready_manual_delivery"}:
            return {"state": "approval_required", "order": local, "action": self.stage_delivery(platform, key)}
        if order != "planned":
            return {"state": order, "order": local}
        directory = self.agency.orders.workspace(local) / "input"
        missing = [item for item in attachments if not self.agency.orders.confined(directory / item["name"], directory).is_file()]
        if missing:
            return {"state": "approval_required", "order": local,
                    "actions": [self.stage_download(platform, key, item["key"]) for item in missing]}
        if not attachments:
            return {"state": "awaiting_input", "order": local}
        queued = self.agency.enqueue_order(local)
        return {"state": "queued" if queued else "queue_unchanged", "order": local}

    async def _bind_revision(self, platform, key, row, details):
        name = row["local_order"]
        async with self.agency._order_lock(name):
            revision = hashlib.sha256(details.revision.encode()).hexdigest()[:12]
            base = f"{platform}-{key}"
            local = f"{base}-r{revision}"
            previous = self.store.query("""SELECT local_order FROM market_order_revisions
                WHERE platform=? AND remote_id=? AND revision=?""", (platform, key, revision))
            if previous:
                return previous[0]["local_order"] == name
            if not details.brief or not details.attachments:
                return False
            workspace = self.agency.orders.workspace(name)
            spec = json.loads(self.agency.orders.confined(workspace / "requirements.json", workspace).read_text(encoding="utf-8"))
            uploaded = {item.name for item in details.attachments}
            required = set(spec.get("attachments") or [spec.get("source")])
            if not required <= uploaded:
                return False
            if self.store.query("""SELECT 1 FROM external_actions WHERE platform=? AND kind='delivery' AND target=?
                                  AND state IN ('executing','unknown')""", (platform, key)):
                return False
            if not self.store.query("SELECT 1 FROM orders WHERE id=?", (local,)):
                old = self.store.query("SELECT status FROM orders WHERE id=?", (name,))[0]["status"]
                if old not in {"qa_passed", "ready_manual_delivery", "delivered"}:
                    return False
                # Separate directories and QA artifacts for each confirmed revision.
                await drain_thread(lambda: self.agency.orders.create(local, details.brief, spec, replaces=name))
            with self.store.connection(immediate=True) as db:
                db.execute("UPDATE market_records SET local_order=? WHERE platform=? AND kind='order' AND remote_id=?",
                           (local, platform, key))
                db.execute("INSERT INTO market_order_revisions VALUES(?,?,?,?)", (platform, key, revision, local))
            return True

    async def _automatic_action(self, identity):
        action = self.actions.get(identity)
        if not action or self.agency.stopped():
            return False
        operation = CAPABILITIES[action["kind"]]
        required = (operation, "upload_order_file") if action["kind"] == "delivery" else (operation,)
        if not all(self.agency.can_release(action["platform"], cap) for cap in required):
            return False
        if action["state"] == "pending" and not self.actions.authorize_full_auto(identity):
            return False
        if action["state"] not in {"pending", "approved"}:
            return False
        try:
            outcome = await self.execute_approved(identity)
        except PermissionError:
            return False
        if outcome.state == "confirmed" and action["kind"] == "delivery":
            self.store.write("UPDATE orders SET status='delivered',updated_at=? WHERE id=?",
                             (now(), action["payload"]["order_id"]))
        return outcome.state == "confirmed"

    async def _negotiate_proposal(self, key, details):
        active = self.agency.intelligent
        if not details.source_project or not details.messages:
            return
        inbox = details.messages[-1]
        if inbox.direction != "inbound":
            return
        previous = self.store.query("SELECT action_id FROM market_negotiations WHERE platform='kwork' AND remote_id=? AND message_id=?",
                                    (key, inbox.key))
        if previous:
            await self._automatic_action(previous[0]["action_id"])
            return
        if not active or not self.agency._available_jobs() or self.store.control_paused("role", "Negotiator"):
            return
        project = self.store.query("""SELECT p.description FROM projects p JOIN offers o
            ON o.platform=p.platform AND o.project_id=p.id WHERE p.platform='kwork' AND p.id=? AND o.status='sent'""",
                                   (details.source_project,))
        if not project:
            return
        from .dag import Node
        from .engine import pilot_text

        history = [{"direction": msg.direction, "body": pilot_text(msg.body[:700])} for msg in details.messages[-6:]]
        output = await active.dag.execute(f"proposal-negotiation/{key}/{inbox.key}", [
            Node("reply", "Negotiator", lambda _: active.routes.negotiate(pilot_text(project[0]["description"][:1800]), history))
        ])
        decision = output["reply"]
        if decision["requirements_changed"]:
            body = "Получил уточнение. Сверю обновлённые условия перед подтверждением."
        elif decision["questions"]:
            questions = [pilot_text(x.strip()) for x in decision["questions"][:3]
                         if isinstance(x, str) and x.strip().endswith("?") and "₽" not in x]
            body = "\n".join(questions)
        else:
            # The model may identify agreed facts. It does not commit price, dates or payment through chat.
            body = "Спасибо за ответ. Ознакомлюсь с деталями задачи."
        if not body or len(body) > 1000:
            return
        identity = self.stage_message("kwork", "thread", key, body, incoming=inbox.key)
        self.store.write("INSERT OR IGNORE INTO market_negotiations VALUES('kwork',?,?,?)", (key, inbox.key, identity))
        await self._automatic_action(identity)

    async def full_auto_cycle(self):
        settings = self.store.settings()
        if (self.agency.stopped() or not self.agency.external_writes or settings["mode"] != "full_auto"
                or not settings["mvp_verified"] or settings["paused"] or settings["halted"] or settings["draining"]):
            return
        await self.refresh("kwork", "order")
        for row in self.store.query("""SELECT r.remote_id FROM market_records r LEFT JOIN market_expectations e
            ON e.platform=r.platform AND e.order_id=r.remote_id WHERE r.platform='kwork' AND r.kind='order'
            AND (r.status NOT IN ('cancelled','accepted','closed') OR
                 r.status IN ('accepted','closed') AND coalesce(e.payment_state,'unknown') IN ('unknown','unpaid'))
            ORDER BY r.changed_at LIMIT ?""", (self.store.active_limit(settings),)):
            if self.agency.stopped():
                return
            result = await self.advance("kwork", row["remote_id"])
            pending = result.get("actions", [result["action"]] if "action" in result else [])
            for identity in pending:
                await self._automatic_action(identity)
        if not self.agency.can_release("kwork", "send_order_message"):
            return
        await self.refresh("kwork", "thread")
        for row in self.store.query("""SELECT remote_id FROM market_records WHERE platform='kwork' AND kind='thread'
            ORDER BY changed_at LIMIT 3"""):
            if self.agency.stopped():
                return
            details = await self.refresh_details("kwork", "thread", row["remote_id"])
            await self._negotiate_proposal(row["remote_id"], details)

    async def import_order(self, platform, key, spec):
        row = self.record(platform, "order", key)
        order_id = f"{platform}-{key}"
        if not row["brief"]:
            raise PlatformError("Перед импортом нужно подтвердить ТЗ со страницы заказа")
        async with self.agency._order_lock(order_id):
            row = self.record(platform, "order", key)
            if row["local_order"]:
                return row["local_order"]
            work = self.agency.orders.workspace(order_id)
            if work.exists():
                raise PlatformError("Каталог локального заказа уже занят")
            await drain_thread(self.agency.orders.create, order_id, row["brief"], spec)
            with self.store.connection(immediate=True) as db:
                db.execute("UPDATE market_records SET local_order=? WHERE platform=? AND kind='order' AND remote_id=?",
                           (order_id, platform, key))
                db.execute("""INSERT INTO messages(order_id,direction,body,created_at)
                    SELECT ?,direction,body,observed_at FROM market_messages WHERE platform=? AND kind='order' AND remote_id=?""",
                           (order_id, platform, key))
        # Import only creates a local order. Queueing is a separate owner operation.
        return order_id

    def stage_message(self, platform, kind, key, body, *, incoming=None):
        row = self.record(platform, kind, key)
        body = body.strip()
        if not 1 <= len(body) <= 3000:
            raise ValueError("Сообщение должно содержать от 1 до 3000 символов")
        payload = {"section": kind, "path": row["path"], "text": body}
        if incoming is not None:
            payload["incoming_message_id"] = incoming
        return self.actions.request(platform, "message", key, payload)

    def stage_download(self, platform, key, attachment_id):
        row = self.record(platform, "order", key)
        found = [entry for entry in json.loads(row["attachments"] or "[]") if entry["key"] == attachment_id]
        if not row["local_order"] or len(found) != 1:
            raise PlatformError("Вложение или его локальный заказ ещё не подтверждены")
        return self.actions.request(platform, "download", key, {"section": "order", "order_id": row["local_order"],
                                                               "path": row["path"],
                                                               "attachment": attachment_id, "name": found[0]["name"]})

    def stage_delivery(self, platform, key):
        row = self.record(platform, "order", key)
        if not row["local_order"]:
            raise PlatformError("Сначала импортируйте заказ")
        folder = self.agency.orders.workspace(row["local_order"])
        report_path = self.agency.orders.confined(folder / "qa/result.json", folder / "qa")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report["status"] != "qa_passed":
            raise PlatformError("Результат ещё не прошёл QA")
        artifact = self.agency.orders.confined(folder / "output" / report["file"], folder / "output")
        if digest(artifact) != report["sha256"]:
            raise PlatformError("Результат изменился после QA")
        return self.actions.request(platform, "delivery", key, {"section": "order", "order_id": row["local_order"],
                                                                  "path": row["path"],
                                                                  "name": artifact.name, "sha256": report["sha256"],
                                                                  "qa_sha256": digest(report_path)})

    async def execute_approved(self, identity, *, acceptance=False):
        action = self.actions.get(identity)
        if not action or action["state"] != "approved":
            raise PermissionError("Требуется подтверждение владельца")
        platform, kind, payload = action["platform"], action["kind"], action["payload"]
        adapter = self.agency.platforms.get(platform)
        capability = CAPABILITIES[kind]
        if acceptance:
            from .kwork import Kwork
            if not isinstance(adapter, Kwork):
                raise PermissionError("Техническая приёмка доступна только через рабочий браузерный адаптер")

        def guard():
            settings = self.store.settings()
            full = settings["mode"] == "full_auto" and self.store.query(
                "SELECT 1 FROM action_mandates WHERE id=? AND source='owner_full_auto'", (identity,))
            return bool(adapter and not self.agency.stopped() and not settings["paused"] and not settings["halted"] and not settings["draining"]
                        and self.agency.external_writes
                        and ((settings["mode"] == "semi_auto" and acceptance) or
                             ((settings["mode"] == "semi_auto" or full) and settings["mvp_verified"]
                              and self.agency.can_release(platform, capability))))

        if not guard():
            raise PermissionError("Рабочая операция остановлена или не прошла живую приёмку текущей версии")
        row = self.record(platform, payload["section"], action["target"])
        if row["path"] != payload.get("path"):
            raise PlatformError("Адрес заказа или диалога изменился после подтверждения")
        ref = self.ref(row)
        state, detail, started = "unknown", "Операция прервалась, требуется сверка истории", False

        def before(baseline=None):
            nonlocal started
            if started:
                if not guard():
                    raise PermissionError("Дальнейшее выполнение остановлено")
            else:
                self.actions.begin(identity, guard, baseline)
                started = True

        async with self.agency._order_lock(row["local_order"] or f"{platform}/{ref.key}"), self.agency._platform_io:
            if not acceptance:
                self.agency._check_order_io(adapter, capability)
            elif not guard():
                raise PermissionError("Контролируемая приёмка остановлена")
            try:
                if kind == "message":
                    result = await adapter.send_order_message(ref, payload["text"], before)
                elif kind == "download":
                    if row["local_order"] != payload["order_id"]:
                        raise PlatformError("Изменилась привязка каталога заказа")
                    folder = self.agency.orders.workspace(payload["order_id"]) / "input"
                    target = self.agency.orders.confined(folder / payload["name"], folder)
                    item = MarketplaceAttachment(payload["attachment"], payload["name"])
                    result = await adapter.download_order_attachment(ref, item, target, before)
                else:
                    if row["local_order"] != payload["order_id"]:
                        raise PlatformError("Изменилась привязка каталога заказа")
                    workspace = self.agency.orders.workspace(payload["order_id"])
                    qa = self.agency.orders.confined(workspace / "qa/result.json", workspace / "qa")
                    if digest(qa) != payload["qa_sha256"]:
                        raise PlatformError("Отчёт QA изменился после подтверждения")
                    file = await drain_thread(lambda: self.agency.orders.prepare_delivery(payload["order_id"], approved=True))
                    if file.name != payload["name"] or digest(file) != payload["sha256"]:
                        raise PlatformError("Файл изменился после подтверждения")
                    result = await adapter.deliver_order_file(ref, file, before)
                if not started:
                    raise PlatformError("Адаптер не подтвердил начало согласованной операции")
                state, detail = ("confirmed" if result.state == "confirmed" else "unknown"), result.detail
                if state == "confirmed" and acceptance:
                    from .release import record_kwork_acceptance

                    operations = (capability, "upload_order_file") if kind == "delivery" else (capability,)
                    record_kwork_acceptance(self.store, operations, identity)
                return result
            finally:
                if started:
                    self.actions.finish(identity, state, detail)

    async def reconcile_message(self, identity):
        action = self.actions.get(identity)
        if not action or action["kind"] != "message" or action["state"] != "unknown":
            return False
        records = self.store.query("SELECT baseline FROM action_attempt_evidence WHERE id=?", (identity,))
        if not records:
            return False
        payload = action["payload"]
        row = self.record(action["platform"], payload["section"], action["target"])
        if row["path"] != payload.get("path"):
            return False
        seen = set(json.loads(records[0]["baseline"]))
        if not seen:
            return False
        result = await self.refresh_details(action["platform"], payload["section"], action["target"])
        matches = [m for m in result.messages if m.direction == "outbound" and m.key not in seen and m.body == payload["text"]]
        return len(matches) == 1 and self.actions.reconcile(identity, "Новая исходящая запись найдена при сверке истории")
