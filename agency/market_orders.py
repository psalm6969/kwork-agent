"""Platform order intake and approved operation boundary for the shared executor."""
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import sqlite3
import json

from .approvals import Actions
from .assessment import execution_spec
from .orders import OrderError, digest
from .platform import MarketplaceAttachment, MarketplaceRef, PlatformError, Submission, drain_thread, order_revision
from .store import now
from .resilience import StageRetries


DELIVERY_HOLD = "Автоматическая сдача удержана. Для Kwork не подтверждена условная отправка по версии заказа."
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
CREATE TABLE IF NOT EXISTS market_scope (
 platform TEXT NOT NULL, remote_id TEXT NOT NULL, revision TEXT NOT NULL, snapshot TEXT NOT NULL,
 PRIMARY KEY(platform,remote_id,revision)
);
CREATE TABLE IF NOT EXISTS market_order_revisions (
 platform TEXT, remote_id TEXT, revision TEXT NOT NULL, local_order TEXT NOT NULL,
 PRIMARY KEY(platform,remote_id,revision)
);
CREATE TABLE IF NOT EXISTS market_revision_heads (
 platform TEXT NOT NULL, remote_id TEXT NOT NULL, revision TEXT NOT NULL,
 PRIMARY KEY(platform,remote_id)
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
        self.retries = StageRetries(agency)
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

    def revision(self, row):
        revisions = self.store.query("SELECT revision FROM market_revision_heads WHERE platform=? AND remote_id=?",
                                     (row["platform"], row["remote_id"]))
        return revisions[0]["revision"] if revisions else order_revision(
            row["brief"], (MarketplaceAttachment(**item) for item in json.loads(row["attachments"] or "[]")))

    def bound_revision(self, row):
        revisions = self.store.query("""SELECT revision FROM market_order_revisions WHERE platform=? AND remote_id=?
            AND local_order=?""", (row["platform"], row["remote_id"], row["local_order"]))
        return revisions[0]["revision"] if revisions else None

    def require_current_order(self, row, revision=None):
        current = self.revision(row)
        if not row["local_order"] or current != self.bound_revision(row) or revision is not None and current != revision:
            raise PlatformError("ТЗ или исходные вложения изменились, требуется новая версия заказа и QA")
        return current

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

    async def refresh_details(self, platform, kind, key, *, expected_project=None, candidate=None):
        ref = candidate or self.ref(self.record(platform, kind, key))
        method = {"order": "read_order", "thread": "read_conversation"}[kind]
        adapter = self.agency.platforms[platform]
        async with self.agency._platform_io:
            self.agency._check_order_io(adapter, method)
            details = await getattr(adapter, method)(ref)
        if expected_project is not None and details.source_project != expected_project:
            raise PlatformError("Не подтверждена связь с выбранным проектом")
        if details.ref.key != key or details.ref.path != ref.path:
            raise PlatformError("Адаптер вернул содержимое другого заказа или диалога")
        if candidate:
            self.register_reference(platform, kind, candidate)
        row = self.record(platform, kind, key)
        if row["path"] != ref.path:
            raise PlatformError("Изменился адрес операции")
        stamp = now()
        with self.store.connection(immediate=True) as db:
            db.execute("""UPDATE market_records SET brief=?,attachments=?,changed_at=?,status=coalesce(?,status)
                WHERE platform=? AND kind=? AND remote_id=?""",
                       (details.brief, json.dumps([asdict(item) for item in details.attachments], ensure_ascii=False),
                        stamp, details.observed_state, platform, kind, key))
            if kind == "order":
                revision = order_revision(details.brief, details.attachments, details.revision)
                offer = db.execute("""SELECT p.description,o.body,o.price,o.days FROM projects p LEFT JOIN offers o
                    ON p.platform=o.platform AND p.id=o.project_id AND o.status='sent'
                    WHERE p.platform=? AND p.id=?""",(platform,details.source_project)).fetchone()
                snapshot = json.dumps(dict(source=details.source_project, original=dict(offer) if offer else None,
                    scope=details.brief, attachments=[asdict(item) for item in details.attachments],
                    incoming=[asdict(m) for m in details.messages if m.direction=="inbound"]),
                    sort_keys=True,ensure_ascii=False)
                db.execute("INSERT OR IGNORE INTO market_scope VALUES(?,?,?,?)",(platform,key,revision,snapshot))
                changed = db.execute("""SELECT 1 FROM market_scope WHERE platform=? AND remote_id=?
                    AND revision=? AND snapshot<>?""",(platform,key,revision,snapshot)).fetchone()
                if changed:
                    db.execute("UPDATE market_scope SET snapshot=? WHERE platform=? AND remote_id=? AND revision=?",
                               (snapshot,platform,key,revision))
                    db.execute("""UPDATE orders SET status='revision_required',updated_at=?
                        WHERE id=? AND status NOT IN ('superseded','accepted','closed','cancelled','delivered')""",
                        (stamp,row["local_order"]))
                    db.execute("""UPDATE external_actions SET state='stale',changed_at=? WHERE platform=?
                        AND target=? AND state IN ('pending','approved') AND kind IN ('download','delivery')""",
                        (stamp,platform,key))
                # Keep immutable scope history independently of the platform's revision tag.
                db.execute("INSERT OR IGNORE INTO market_scope VALUES(?,?,?,?)",
                           (platform,key,"scope:"+sha256(snapshot.encode()).hexdigest(),snapshot))
                db.execute("INSERT OR REPLACE INTO market_revision_heads VALUES(?,?,?)", (platform, key, revision))
                if row["local_order"]:
                    db.execute("""UPDATE orders SET status='revision_required',updated_at=? WHERE id=?
                        AND status IN ('planned','waiting_quota','qa_passed','ready_manual_delivery','needs_review')
                        AND NOT EXISTS (SELECT 1 FROM market_order_revisions
                            WHERE platform=? AND remote_id=? AND local_order=? AND revision=?)""",
                               (stamp, row["local_order"], platform, key, row["local_order"], revision))
                db.execute("""UPDATE external_actions SET state='stale',detail=?,changed_at=?
                    WHERE platform=? AND target=? AND kind IN ('download','delivery')
                    AND state IN ('pending','approved') AND json_extract(payload,'$.revision') IS NOT ?""",
                           ("ТЗ или вложения изменились", stamp, platform, key, revision))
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
            try:
                self.store.observe_market_finance(
                    platform, key, expected=details.expected_kopecks, events=details.finance,
                    unpaid=details.observed_state in {"active", "submitted", "changes_requested"},
                    expected_commission=details.expected_commission_kopecks, expected_net=details.expected_net_kopecks)
            except (ValueError, OSError, sqlite3.Error) as exc:
                self.store.error("Kwork · финансовая сверка", str(exc))
        return details

    async def advance(self, platform, key):
        """Advance a confirmed order up to its next local stage or approved-operation boundary."""
        details = await self.refresh_details(platform, "order", key)
        row = self.record(platform, "order", key)
        state = row["status"]
        for pending in self.store.query("""SELECT id FROM external_actions WHERE platform=? AND target=?
            AND kind IN ('download','delivery') AND state='unknown'""", (platform, key)):
            await self.reconcile_action(pending["id"], details=details)
        if state in {"accepted", "closed", "cancelled"} and row["local_order"]:
            self.store.write("UPDATE orders SET status=?,updated_at=? WHERE id=?", (state, now(), row["local_order"]))
        if state in {"submitted", "accepted", "closed", "cancelled"}:
            return {"state": state, "order": row["local_order"]}
        revised = row["local_order"] and self.store.query(
            "SELECT 1 FROM orders WHERE id=? AND status='revision_required'",(row["local_order"],))
        if state in {"active", "changes_requested"} and row["local_order"] and (
                revised or self.bound_revision(row) != self.revision(row)):
            if not await self._bind_revision(platform, key, row, details):
                return {"state": "revision_review", "order": row["local_order"]}
            row = self.record(platform, "order", key)
        elif state == "changes_requested" and (self.store.settings()["mode"] != "full_auto" or not row["local_order"]):
            return {"state": "revision_review", "order": row["local_order"]}
        if state not in {"active", "changes_requested"} or not row["brief"]:
            return {"state": "unverified_order", "order": row["local_order"]}
        attachments = json.loads(row["attachments"] or "[]")
        if not row["local_order"]:
            spec = execution_spec(self.agency, row["brief"], [item["name"] for item in attachments])
            if not spec:
                return {"state": "scope_review", "order": None}
            local = await self.import_order(platform, key, spec)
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
        if not attachments and not execution_spec(self.agency, row["brief"], []):
            return {"state": "awaiting_input", "order": local}
        self.verify_order_inputs(row, self.require_current_order(row))
        queued = self.agency.enqueue_order(local)
        return {"state": "queued" if queued else "queue_unchanged", "order": local}

    async def _bind_revision(self, platform, key, row, details):
        name = row["local_order"]
        async with self.agency._order_lock(name):
            revision = self.revision(row)
            base = f"{platform}-{key}"
            local = f"{base}-r{revision[:16]}"
            if not self.store.query("SELECT 1 FROM events WHERE label=? AND info=?",
                                    ("Project Manager · пересмотр ТЗ", local)):
                self.store.event("Project Manager · пересмотр ТЗ", local)
            if self.store.settings()["mode"] != "full_auto":
                return False
            previous = self.store.query("""SELECT local_order FROM market_order_revisions
                WHERE platform=? AND remote_id=? AND revision=?""", (platform, key, revision))
            if previous and previous[0]["local_order"] != name:
                return False
            if not details.brief:
                return False
            workspace = self.agency.orders.workspace(name)
            spec = json.loads(self.agency.orders.confined(workspace / "requirements.json", workspace).read_text(encoding="utf-8"))
            updated = execution_spec(self.agency, details.brief, [item.name for item in details.attachments])
            if not updated:
                return False
            if updated.get("kind")!=spec.get("kind") or details.brief != self.agency.orders.confined(
                    workspace/"task.md",workspace).read_text(encoding="utf8"):
                return False
            if any(updated.get(k)!=spec.get(k) for k in ("runtime","source","deliverable","web")):
                return False
            snapshot = self.store.query("SELECT snapshot FROM market_scope WHERE platform=? AND remote_id=? AND revision=?",
                                        (platform,key,revision))
            if not snapshot:
                return False
            scope = snapshot[0]["snapshot"]
            current = sha256(scope.encode()).hexdigest()
            if previous:
                old_scope = self.store.query("SELECT snapshot FROM market_scope WHERE platform=? AND remote_id=? AND revision=?",
                    (platform,key,"scope:"+spec.get("scope_sha256","")))
                if not old_scope or spec["kind"]!="technical_project":
                    return False
                prior,latest = json.loads(old_scope[0]["snapshot"]),json.loads(scope)
                history = prior.pop("incoming")
                messages = latest.pop("incoming")
                if (prior!=latest or len(messages)<=len(history) or messages[:len(history)]!=history
                        or len({m["key"] for m in messages})!=len(messages)):
                    return False
                local = f"{base}-c{current[:16]}"
            spec = {**spec,**updated,"revision":revision,"previous_order":name,"scope_sha256":current}
            if spec.get("negotiation"):
                return False
            if self.store.query("""SELECT 1 FROM external_actions WHERE platform=? AND kind='delivery' AND target=?
                                  AND state IN ('executing','unknown')""", (platform, key)):
                return False
            if not self.store.query("SELECT 1 FROM orders WHERE id=?", (local,)):
                old = self.store.query("SELECT status FROM orders WHERE id=?", (name,))[0]["status"]
                if old not in {"planned", "waiting_quota", "qa_passed", "ready_manual_delivery", "delivered",
                               "needs_review", "expired", "unsupported", "revision_required"}:
                    return False
                # Separate directories and QA artifacts for each confirmed revision.
                await drain_thread(lambda: self.agency.orders.create(local, details.brief, spec, replaces=name))
            with self.store.connection(immediate=True) as db:
                db.execute("UPDATE market_records SET local_order=? WHERE platform=? AND kind='order' AND remote_id=?",
                           (local, platform, key))
                db.execute("INSERT OR REPLACE INTO market_order_revisions VALUES(?,?,?,?)", (platform, key, revision, local))
            return True

    def _allows_automatic_delivery(self, platform):
        adapter = self.agency.platforms.get(platform)
        return adapter is not None and all(
            getattr(adapter, flag, False) is True for flag in
            ("delivery_revision_atomic", "supports_transfer_evidence", "supports_delivery_snapshot"))

    async def _automatic_action(self, identity):
        action = self.actions.get(identity)
        if not action or action["state"] not in {"pending", "approved"} or self.agency.stopped():
            return False
        if action["kind"] == "delivery" and not self._allows_automatic_delivery(action["platform"]):
            if action["detail"] != DELIVERY_HOLD:
                self.actions.phase(identity, "automatic_delivery_held", {"reason": DELIVERY_HOLD}, state=action["state"])
                self.store.write("UPDATE external_actions SET detail=? WHERE id=? AND state=?", (DELIVERY_HOLD, identity, action["state"]))
            return False
        operation = CAPABILITIES[action["kind"]]
        required = (operation, "upload_order_file") if action["kind"] == "delivery" else (operation,)
        if not all(self.agency.can_release(action["platform"], cap) for cap in required):
            return False
        if action["state"] == "pending" and not self.actions.authorize_full_auto(identity):
            return False
        try:
            outcome = await self.execute_approved(identity)
        except PermissionError:
            return False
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

        history = [{"direction": msg.direction, "body": pilot_text(msg.body)[:700]} for msg in details.messages[-6:]]
        output = await active.dag.execute(f"proposal-negotiation/{key}/{inbox.key}", [
            Node("reply", "Negotiator", lambda _: active.routes.negotiate(pilot_text(project[0]["description"])[:1800], history))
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
        interval = settings["scan_minutes"] * 60
        active = {"Kwork · список заказов", "Kwork · список диалогов"}
        await self.retries.run("Kwork · список заказов", lambda: self.refresh("kwork", "order"), interval)
        for row in self.store.query("""SELECT r.remote_id FROM market_records r LEFT JOIN market_settlements e
            ON e.platform=r.platform AND e.order_id=r.remote_id WHERE r.platform='kwork' AND r.kind='order'
            AND (r.status NOT IN ('cancelled','accepted','closed') OR
                 (r.status IN ('accepted','closed') OR r.status='cancelled' AND e.income_kopecks>0)
                 AND (coalesce(e.state,'unknown') IN ('unknown','unpaid','partial')
                      OR e.state='confirmed' AND e.updated_at<=?)
                 OR EXISTS (SELECT 1 FROM external_actions a WHERE a.platform=r.platform AND a.target=r.remote_id
                            AND a.kind IN ('download','delivery') AND a.state='unknown'))
            ORDER BY r.changed_at LIMIT ?""", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                                                  self.store.active_limit(settings))):
            key = row["remote_id"]
            stage = f"Kwork · заказ {key}"
            active.add(stage)

            async def advance_one():
                result = await self.advance("kwork", key)
                pending = result.get("actions", [result["action"]] if "action" in result else [])
                for identity in pending:
                    await self._automatic_action(identity)

            await self.retries.run(stage, advance_one, interval, success_interval=0)
        if self.agency.can_release("kwork", "send_order_message"):
            await self.retries.run("Kwork · список диалогов", lambda: self.refresh("kwork", "thread"), interval)
            for row in self.store.query("""SELECT remote_id FROM market_records WHERE platform='kwork' AND kind='thread'
                ORDER BY changed_at LIMIT 3"""):
                key = row["remote_id"]
                stage = f"Kwork · диалог {key}"
                active.add(stage)

                async def negotiate():
                    details = await self.refresh_details("kwork", "thread", key)
                    for pending in self.store.query("""SELECT id FROM external_actions WHERE platform='kwork'
                        AND kind='message' AND target=? AND state='unknown' AND json_extract(payload,'$.section')='thread'""", (key,)):
                        await self.reconcile_action(pending["id"], details=details)
                    await self._negotiate_proposal(key, details)

                await self.retries.run(stage, negotiate, interval, success_interval=0)
        self.retries.prune(active)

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
            revision = self.revision(row)
            snapshot = self.store.query("SELECT snapshot FROM market_scope WHERE platform=? AND remote_id=? AND revision=?",
                                        (platform,key,revision))
            if snapshot:
                from hashlib import sha256
                spec = dict(spec,revision=revision,scope_sha256=sha256(snapshot[0]["snapshot"].encode()).hexdigest())
            await drain_thread(self.agency.orders.create, order_id, row["brief"], spec)
            with self.store.connection(immediate=True) as db:
                db.execute("UPDATE market_records SET local_order=? WHERE platform=? AND kind='order' AND remote_id=?",
                           (order_id, platform, key))
                db.execute("INSERT INTO market_order_revisions VALUES(?,?,?,?)",
                           (platform, key, self.revision(row), order_id))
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
        revision = self.require_current_order(row)
        return self.actions.request(platform, "download", key, {"section": "order", "order_id": row["local_order"],
                                                               "path": row["path"],
                                                               "attachment": attachment_id, "name": found[0]["name"],
                                                               "revision": revision, "source_sha256": found[0].get("sha256")})

    def verify_order_inputs(self, row, revision):
        workspace = self.agency.orders.workspace(row["local_order"])
        directory = workspace / "input"
        spec = json.loads(self.agency.orders.confined(workspace/"requirements.json",workspace).read_text(encoding="utf8"))
        if spec.get("scope_sha256") or self.store.settings()["mode"]=="full_auto":
            snapshots = self.store.query("SELECT snapshot FROM market_scope WHERE platform=? AND remote_id=? AND revision=?",
                                         (row["platform"],row["remote_id"],revision))
            if (not snapshots or spec.get("revision")!=revision or
                    sha256(snapshots[0]["snapshot"].encode()).hexdigest()!=spec.get("scope_sha256")):
                raise PlatformError("Order scope needs revalidation")
            if self.store.settings()["mode"]=="full_auto":
                expected = sorted(a["name"] for a in json.loads(row["attachments"] or "[]"))
                if sorted(p.name for p in directory.iterdir())!=expected:
                    raise PlatformError("Unexpected order inputs")
        downloads = self.store.query("""SELECT a.state,a.payload,p.evidence FROM external_actions a LEFT JOIN action_phases p
            ON p.id=a.id AND p.phase='download_saved' WHERE a.platform=? AND a.kind='download'
            AND a.target=? AND json_extract(a.payload,'$.revision')=?
            AND json_extract(a.payload,'$.order_id')=?""", (row["platform"], row["remote_id"], revision, row["local_order"]))
        receipts = {json.loads(entry["payload"])["attachment"]: entry for entry in downloads}
        for source in json.loads(row["attachments"] or "[]"):
            entry = receipts.get(source["key"])
            if entry and entry["state"] != "confirmed":
                raise PlatformError("Исходное вложение требует сверки")
            checksum = source.get("sha256") or (json.loads(entry["evidence"])["sha256"] if entry and entry["evidence"] else None)
            if not checksum and self.store.settings()["mode"]=="full_auto":
                raise PlatformError("Unverified attachment")
            if checksum:
                target = self.agency.orders.confined(directory / source["name"], directory)
                if not target.is_file() or digest(target) != checksum:
                    raise PlatformError("Хеш исходного вложения изменился")

    def stage_delivery(self, platform, key):
        row = self.record(platform, "order", key)
        if not row["local_order"]:
            raise PlatformError("Сначала импортируйте заказ")
        revision = self.require_current_order(row)
        self.verify_order_inputs(row, revision)
        folder = self.agency.orders.workspace(row["local_order"])
        report_path = self.agency.orders.confined(folder / "qa/result.json", folder / "qa")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if report["status"] != "qa_passed":
            raise PlatformError("Результат ещё не прошёл QA")
        try:
            artifact = self.agency.orders.verified_delivery(row["local_order"])
        except OrderError as exc:
            raise PlatformError(str(exc)) from None
        return self.actions.request(platform, "delivery", key, {"section": "order", "order_id": row["local_order"],
                                                                  "path": row["path"],
                                                                  "name": artifact.name, "sha256": report["sha256"],
                                                                  "qa_sha256": digest(report_path), "revision": revision})

    async def stage_fresh_delivery(self, platform, key):
        if platform not in self.agency.platforms:
            raise PlatformError("Для свежей проверки ТЗ используйте market-sync order ID --advance в разрешённом контуре")
        details = await self.refresh_details(platform, "order", key)
        if details.observed_state not in {"active", "changes_requested"}:
            raise PlatformError("Состояние заказа не допускает подготовку к сдаче")
        return self.stage_delivery(platform, key)

    async def execute_approved(self, identity, *, acceptance=False, expected_project=None, scope_guard=None):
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

        mode = self.store.settings()["mode"]
        strict_delivery = kind == "delivery" and (acceptance or expected_project is not None or mode == "full_auto")

        def guard():
            settings = self.store.settings()
            if (settings["mode"] != mode or self.agency.platforms.get(platform) is not adapter
                    or action["expires_at"] <= now()):
                return False
            if kind == "delivery" and settings["mode"] == "full_auto" and (
                    not self._allows_automatic_delivery(platform) or acceptance
                    or not strict_delivery):
                return False
            if kind == "delivery" and not acceptance and not self.agency.can_release(platform, "upload_order_file") and (strict_delivery or getattr(adapter, "requires_release", False)):
                return False
            full = bool(self.store.query(
                "SELECT 1 FROM action_mandates WHERE id=? AND source='owner_full_auto'", (identity,)))
            if full != (mode=="full_auto"):
                return False
            return bool(adapter and not self.agency.stopped() and not settings["paused"] and not settings["halted"] and not settings["draining"]
                        and self.agency.external_writes
                        and ((settings["mode"] == "semi_auto" and acceptance) or
                             ((settings["mode"] == "semi_auto" or full) and settings["mvp_verified"]
                              and self.agency.can_release(platform, capability))))

        if kind == "delivery" and self.store.settings()["mode"] == "full_auto" and not self._allows_automatic_delivery(platform):
            raise PermissionError(DELIVERY_HOLD)
        if not guard():
            raise PermissionError("Рабочая операция остановлена или не прошла живую приёмку текущей версии")
        row = self.record(platform, payload["section"], action["target"])
        if row["path"] != payload.get("path"):
            raise PlatformError("Адрес заказа или диалога изменился после подтверждения")
        if kind in {"download", "delivery"}:
            try:
                fresh = await self.refresh_details(platform, "order", action["target"], expected_project=expected_project)
                row = self.record(platform, "order", action["target"])
                self.require_current_order(row, payload.get("revision"))
                if fresh.observed_state is not None and fresh.observed_state not in {"active", "changes_requested"}:
                    raise PlatformError("Состояние заказа изменилось перед операцией")
                if not payload.get("revision"):
                    raise PlatformError("Подтвердите операцию заново для текущей версии заказа")
            except (PlatformError, OSError) as exc:
                self.actions.phase(identity, "before_attempt_failed", {"reason": str(exc)[:180]}, state="approved")
                raise
        ref = self.ref(row)
        state, detail, started = "unknown", "Операция прервалась, требуется сверка истории", False

        def before(baseline=None):
            nonlocal started
            if scope_guard:
                scope_guard(baseline)
            if kind in {"download", "delivery"}:
                latest = self.record(platform, "order", action["target"])
                if latest["path"] != ref.path or latest["local_order"] != payload["order_id"]:
                    raise PlatformError("Заказ изменился после подтверждения")
                self.require_current_order(latest, payload["revision"])
                if kind == "delivery":
                    self.verify_order_inputs(latest, payload["revision"])
                    if self.agency.orders.verified_delivery(payload["order_id"]).checksum != payload["sha256"]:
                        raise PlatformError("Delivery policy changed")
                    if digest(file) != payload["sha256"] or digest(qa) != payload["qa_sha256"]:
                        raise PlatformError("Файл или QA изменились перед отправкой")
            if started:
                if not guard():
                    raise PermissionError("Дальнейшее выполнение остановлено")
            else:
                self.actions.begin(identity, guard, baseline if baseline is not None else {"revision": payload.get("revision")})
                started = True
            if isinstance(baseline, dict) and "phase" in baseline:
                self.actions.phase(identity, baseline["phase"], baseline)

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
                    item = MarketplaceAttachment(payload["attachment"], payload["name"], payload.get("source_sha256"))
                    options = {}
                    if getattr(adapter, "supports_transfer_evidence", False):
                        options = dict(expected_revision=payload["revision"], record_saved=lambda checksum:
                                       self.actions.phase(identity, "download_saved", {"sha256": checksum}))
                    result = await adapter.download_order_attachment(ref, item, target, before, **options)
                    if result.state == "confirmed" and started:
                        if not target.is_file():
                            result = type(result)("unknown", "В локальном каталоге отсутствует подтверждённое вложение")
                        else:
                            checksum = digest(target)
                            if item.sha256 is not None and checksum != item.sha256:
                                result = type(result)("rejected", "Хеш скачанного исходника не совпал")
                            else:
                                self.actions.phase(identity, "download_saved", {"sha256": checksum})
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
                    options = {"expected_revision": payload["revision"]} if getattr(adapter, "supports_transfer_evidence", False) else {}
                    if getattr(adapter, "supports_delivery_snapshot", False):
                        options["expected_sha256"] = payload["sha256"]
                    result = await adapter.deliver_order_file(ref, file, before, **options)
                    if strict_delivery and result.state in {"confirmed", "rejected"}:
                        transfer = result.transfer
                        evidence = self.store.query("SELECT baseline FROM action_attempt_evidence WHERE id=?", (identity,))
                        baseline = json.loads(evidence[0]["baseline"]).get("receipts") if evidence else None
                        expected = "submitted" if result.state == "confirmed" else "rejected"
                        if (not transfer or not transfer.key or not isinstance(baseline, list) or transfer.key in baseline
                                or transfer.name != file.name or transfer.sha256 != payload["sha256"]
                                or transfer.state != expected):
                            result = Submission("unknown", "Нет новой однозначной квитанции результата")
                        else:
                            self.actions.phase(identity, "submission_receipt", asdict(transfer))
                if not started:
                    raise PlatformError("Адаптер не подтвердил начало согласованной операции")
                state, detail = (result.state if result.state in {"confirmed", "rejected"} else "unknown"), result.detail
                if state == "confirmed" and acceptance:
                    from .release import record_kwork_acceptance

                    operations = (capability, "upload_order_file") if kind == "delivery" else (capability,)
                    record_kwork_acceptance(self.store, operations, identity)
                return result
            except (PlatformError, OSError, OrderError, PermissionError) as exc:
                if not started:
                    self.actions.phase(identity, "before_attempt_failed", {"reason": str(exc)[:180]}, state="approved")
                raise
            finally:
                if started:
                    self.actions.finish(identity, state, detail)

    async def reconcile_action(self, identity, *, details=None):
        action = self.actions.get(identity)
        if self.agency.stopped() or not action or action["state"] != "unknown":
            return False
        payload = action["payload"]
        row = self.record(action["platform"], payload["section"], action["target"])
        if row["path"] != payload.get("path"):
            return False
        baseline = self.store.query("SELECT baseline FROM action_attempt_evidence WHERE id=?", (identity,))
        if not baseline:
            return False
        before = json.loads(baseline[0]["baseline"])
        kind = action["kind"]
        if kind == "download":
            if not payload.get("revision") or not payload.get("order_id"):
                return False
            directory = self.agency.orders.workspace(payload["order_id"]) / "input"
            target = self.agency.orders.confined(directory / payload["name"], directory)
            saved = self.store.query("SELECT evidence FROM action_phases WHERE id=? AND phase='download_saved'", (identity,))
            checksum = json.loads(saved[0]["evidence"])["sha256"] if saved else payload.get("source_sha256")
            return bool(checksum and target.is_file() and digest(target) == checksum
                        and self.actions.reconcile(identity, "Вложение подтверждено по хешу сохранённого файла"))
        if details is None:
            details = await self.refresh_details(action["platform"], payload["section"], action["target"])
        if kind == "message":
            if not isinstance(before, list) or not before:
                return False
            matches = [entry for entry in details.messages if entry.direction == "outbound" and entry.key not in before
                       and entry.body == payload["text"]]
            return len(matches) == 1 and self.actions.reconcile(identity, "Исходящее сообщение подтверждено по истории")
        if not isinstance(before, dict) or "receipts" not in before or not payload.get("revision"):
            return False
        if (details.ref.key != action["target"] or details.ref.path != payload["path"]
                or row["local_order"] != payload["order_id"] or self.bound_revision(row) != payload["revision"]
                or not isinstance(before["receipts"], list)
                or order_revision(details.brief, details.attachments, details.revision) != payload["revision"]):
            return False
        matches = [entry for entry in details.transfers if entry.key not in before["receipts"]]
        if len(matches) != 1 or not matches[0].key or matches[0].name != payload["name"] or matches[0].sha256 != payload["sha256"]:
            return False
        receipt = matches[0]
        if receipt.state in {"submitted", "rejected"}:
            self.actions.phase(identity, "reconciliation_receipt", asdict(receipt), state="unknown")
            state = "confirmed" if receipt.state == "submitted" else "rejected"
            changed = self.actions.reconcile(identity, "Результат передачи подтверждён по квитанции файла", state=state)
            return changed and state == "confirmed"
        if receipt.state == "uploaded":
            self.actions.phase(identity, "upload_confirmed", asdict(matches[0]), state="unknown")
        return False

    async def reconcile_message(self, identity):
        action = self.actions.get(identity)
        return bool(action and action["kind"] == "message" and await self.reconcile_action(identity))
