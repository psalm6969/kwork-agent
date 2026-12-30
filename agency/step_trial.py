"""Single-project operator trial. No scheduler, unattended approvals or write retries."""
import argparse
import asyncio
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from .assessment import decision, execution_spec
from .dag import RolePaused, TaskDAG, encode
from .engine import Agency, eligible, fingerprint, project_from
from .intelligent import IntelligentOrders, fingerprint_of
from .kwork_exchange import reference
from .market_orders import CAPABILITIES, MarketOrders
from .orders import OrderExecutor, digest
from .privacy import has_credentials, mask
from .release import BROWSER_WRITES, permits_kwork, version
from .scout import scout_transport, walk_pages
from .store import Store, now


SCHEMA = """
CREATE TABLE IF NOT EXISTS step_trials(
 project TEXT PRIMARY KEY, phase TEXT NOT NULL, ticket TEXT NOT NULL, context TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_trial ON step_trials((1))
 WHERE phase NOT IN ('done','cancelled');
CREATE TABLE IF NOT EXISTS step_log(
 id INTEGER PRIMARY KEY, project TEXT, stage TEXT, started TEXT, ended TEXT, result TEXT,
 revision TEXT, node TEXT, seconds REAL, calls INTEGER, input_tokens INTEGER, output_tokens INTEGER);
"""
WRITES = {**CAPABILITIES, "offer": "submit"}
TERMINAL = {"done", "cancelled"}


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def preflight(state):
    """Never initialize a missing working DB or change it during diagnostics."""
    path = state / "agency.sqlite3"
    info = dict(stop=(state/"stop.flag").exists(), pilot_stop=(state/"sandbox/stage121-execution36/stop.flag").exists(),
                implementation=version(), wallet=None, fee_pct=None, missing=sorted(BROWSER_WRITES))
    if not path.is_file() or Path(str(path)+"-wal").exists():
        return dict(info, reason="Нет закрытого снимка SQLite")
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
    try:
        db.row_factory = sqlite3.Row
        cfg = {k:json.loads(v) for k,v in db.execute("SELECT key,value FROM settings")}
        grant = cfg.get("release") or {}
        receipts = grant.get("live_receipts",{}).get("kwork",{}) if grant.get("version")==info["implementation"] else {}
        pauses = [r[0] for r in db.execute("SELECT name FROM operator_controls WHERE scope='role' AND paused=1")]
        pending = db.execute("""SELECT count(*) FROM offers WHERE platform='kwork'
                             AND status IN ('unknown','sending')""").fetchone()[0]
        return dict(info, mode=cfg.get("mode"), mvp=cfg.get("mvp_verified"), wallet=Store._wallet_state(db),
                    **Store.offer_capacity(db,cfg), unresolved_offers=pending, paused_roles=pauses,
                    switches=[k for k in ("halted","paused","draining") if cfg.get(k)],
                    ai_paused_until=cfg["ai_paused_until"] if cfg["ai_paused_until"]>now() else None,
                    live_offer_used=bool(db.execute("SELECT 1 FROM live_offer_slot").fetchone()),
                    fee_pct=cfg.get("confirmed_fee_pct"), missing=sorted(BROWSER_WRITES-set(receipts)))
    finally:
        db.close()


class StepDAG(TaskDAG):
    """Reopen completed nodes and execute at most one new node per owner command."""
    last = upcoming = None

    async def execute(self, workflow, nodes):
        # A regular project uses a random validation id. Here commands and QA span two processes.
        if "/validation/" in workflow:
            workflow = workflow.rsplit("/",1)[0]+"/"+fingerprint_of([n.context for n in nodes])
        done = {r["node"] for r in self.journal.store.query(
            "SELECT node FROM dag_tasks WHERE workflow=? AND state='done'",(workflow,))}
        prefix = []
        for node in nodes:
            label = node.role+"/"+node.key
            if node.key not in done:
                if self.last:
                    self.upcoming = label
                    raise RolePaused("Ожидается отдельный шаг "+label)
                self.last = label
            prefix.append(node)
            result = await super().execute(workflow,prefix)
        return result


class Trial:
    def __init__(self, agency, project):
        require(re.fullmatch(r"[1-9][0-9]{0,19}",project),"Нужен числовой ID проекта")
        self.a, self.db, self.pid = agency, agency.store, project
        self.api, self.worker = agency.platforms["kwork"], agency.intelligent
        self.market = MarketOrders(agency)
        self.worker.dag = StepDAG(self.worker.journal)
        with self.db.connection(immediate=True) as db:
            db.executescript(SCHEMA)

    def start(self,fee=None):
        self.guard()
        require(not self.offer(),"Для этого проекта уже есть отклик. Нужна сверка")
        require(fee is None or type(fee) is int and 0<=fee<=100,"Проверьте ставку комиссии")
        self.db.write("INSERT INTO step_trials VALUES(?,?,?,?)",(self.pid,"scout",uuid4().hex,encode(dict(fee=fee))))

    def read(self):
        rows = self.db.query("SELECT * FROM step_trials WHERE project=?",(self.pid,))
        require(rows,"Испытание не найдено")
        row = rows[0]
        self.s = json.loads(row["context"])
        return row

    def offer(self):
        rows = self.db.query("SELECT * FROM offers WHERE platform='kwork' AND project_id=?",(self.pid,))
        return rows[0] if rows else None

    def card(self):
        return project_from(self.db.query("SELECT * FROM projects WHERE platform='kwork' AND id=?",(self.pid,))[0])

    def status(self):
        row = self.read()
        s = self.s
        phase = row["phase"]
        out = {k:row[k] for k in ("project","phase","ticket")}
        out["mode"]=self.db.settings()["mode"]
        out.update({k:s[k] for k in ("thread","order","local","revision","next_node","note","action","approved_scope","fee","deadline") if k in s})
        if phase in WRITES:
            item = self.offer() if phase=="offer" else self.market.actions.get(s["action"])
            out["preview"] = ({k:item[k] for k in ("title","body","price","days")} if phase=="offer" else item["payload"])
            out["state"] = item["status" if phase=="offer" else "state"]
            out["confirm"] = fingerprint_of([self.pid,phase,row["ticket"],out["preview"]])
        if phase in ("negotiate","order","confirm"):
            out["latest"]=mask(s["history"][-1]["body"])[:800]
        if phase=="confirm":
            out.update(terms=s["terms"],brief=mask(s["brief"]),files=s["files"])
        if phase=="sales":
            out["assessment"] = s["assessment"]
        if phase=="offer":
            report=s["assessment"]
            out.update(commercial=report["commercial"], economics=report["economics"], reason=report["decision_reason"])
            if item["detail"]:
                out["detail"]=mask(item["detail"])[:300]
        return out

    def guard(self):
        cfg = self.db.settings()
        require(not self.a.stopped() and not any(cfg[k] for k in ("paused","halted","draining"))
                and not self.db.control_paused("role","CEO"),"STOP или пауза")
        require(cfg["mode"] in ("dry_run","semi_auto"),"Требуется DRY RUN или SEMI AUTO")

    async def step(self, ticket, *, address=None, deadline=None, confirm=None, owner=None, cancel=False, history=False, acceptance=False):
        row = self.read()
        phase = row["phase"]
        require(row["ticket"]==ticket and phase not in TERMINAL,"Шаг неактуален")
        self.guard()
        require(not history or phase=="offer","Сверка только на этапе отклика")
        require(not acceptance or (phase in WRITES and not history and not cancel),"Приёмка только для конкретного действия")
        if not cancel and phase in WRITES:
            require(confirm==self.status()["confirm"],"Подтвердите точное содержимое действия")
        else:
            require(confirm is None,"На этом этапе запись не предусмотрена")
        s = self.s
        self.worker.dag.last = self.worker.dag.upcoming = None
        start = time.monotonic()
        with self.db.connection(immediate=True) as db:
            claimed_ticket=uuid4().hex
            claim=db.execute("UPDATE step_trials SET ticket=? WHERE project=? AND ticket=?",(claimed_ticket,self.pid,ticket))
            require(claim.rowcount==1,"Шаг уже выполнен")
            cursor = db.execute("SELECT coalesce(max(rowid),0) FROM codex_runs").fetchone()[0]
            db.execute("UPDATE step_log SET result='interrupted',ended=? WHERE project=? AND result='running'",(now(),self.pid))
            log = db.execute("INSERT INTO step_log(project,stage,started,result) VALUES(?,?,?,'running')",
                             (self.pid,phase,now())).lastrowid
        next_phase, outcome = phase,"failed"
        try:
            s.pop("note",None)
            if cancel:
                self.cancel(phase)
                next_phase = "cancelled"
            elif phase in WRITES:
                next_phase = await self.write(phase,owner,history,acceptance,claimed_ticket)
            else:
                next_phase = await self.advance(phase,address,deadline)
            if next_phase in TERMINAL and isinstance(self.db,TrialStore):
                self.db.update(mode="dry_run")
            outcome = "wait" if next_phase==phase and not self.worker.dag.last else "ok"
        except BaseException as exc:
            outcome = type(exc).__name__
            self.read()
            self.s["note"]=mask(str(exc))[:240]
            raise
        finally:
            with self.db.connection(immediate=True) as db:
                usages = [json.loads(r[0] or "{}") for r in db.execute("SELECT usage FROM codex_runs WHERE rowid>?",(cursor,))]
                def total(a,b):
                    counts = [u.get(a,u.get(b)) for u in usages]
                    if all(type(n) is int for n in counts) and not any(u.get("incomplete") for u in usages):
                        return sum(counts)
                db.execute("""UPDATE step_log SET ended=?,result=?,revision=?,node=?,seconds=?,calls=?,
                           input_tokens=?,output_tokens=? WHERE id=?""",
                           (now(),outcome,self.s.get("revision"),self.worker.dag.last,round(time.monotonic()-start,3),
                            len(usages),total("input_tokens","inputTokens"),total("output_tokens","outputTokens"),log))
                db.execute("UPDATE step_trials SET phase=?,ticket=?,context=? WHERE project=?",
                           (next_phase,uuid4().hex,encode(self.s),self.pid))
        return self.status()

    def cancel(self,phase):
        require(phase not in ("buyer","finance"),"Сверьте сдачу и оплату")
        if phase=="offer":
            item=self.offer()
            require(item["status"] not in ("unknown","sending","sent"),"Сначала сверить отклик")
            self.db.write("""UPDATE offers SET status='declined',changed_at=? WHERE platform='kwork'
                          AND project_id=? AND status IN ('approved','draft') AND attempted_at IS NULL""",(now(),self.pid))
        if phase in CAPABILITIES:
            action=self.market.actions.get(self.s["action"])
            require(action["state"] not in ("unknown","executing","confirmed"),"Сначала сверить действие")
        self.revoke()
        if self.s.get("local"):
            self.db.write("UPDATE orders SET status='cancelled',updated_at=? WHERE id=? AND status='revision_required'",
                          (now(),self.s["local"]))
        self.s["note"]="Испытание прекращено локально. Обязательства на площадке сохраняются"

    async def refresh(self, kind, address=None):
        if kind not in self.s:
            ref = reference(address or "", "Пошаговая проверка",kind)
            require(ref,"Укажите ссылку на диалог или заказ")
            details = await self.market.refresh_details("kwork",kind,ref.key,expected_project=self.pid,candidate=ref)
            self.s[kind] = ref.key
            return details
        elif address:
            ref = reference(address,"",kind)
            require(ref and ref.key==self.s[kind],"Подмена адреса")
        return await self.market.refresh_details("kwork",kind,self.s[kind],expected_project=self.pid)

    async def dialogue(self, address=None):
        d = await self.refresh("thread",address)
        return [asdict(m) for m in d.messages]

    def local_scope(self):
        s = self.s
        row = self.market.record("kwork","order",s["order"])
        require(row["local_order"]==s["local"],"Изменилась привязка заказа")
        self.market.require_current_order(row,s["remote_revision"])
        require(self.db.query("SELECT 1 FROM market_scope WHERE platform='kwork' AND remote_id=? AND revision=? AND snapshot=?",
                (s["order"],s["remote_revision"],s["snapshot"])),"Изменилось ТЗ")
        root = self.a.orders.workspace(s["local"])
        require([digest(root/f) for f in ("task.md","requirements.json")]==s["hashes"],"Подмена локального ТЗ")
        return row

    async def check_scope(self):
        s = self.s
        history = await self.dialogue()
        details = await self.refresh("order")
        return (s["history"]==history and s["order_hash"]==self.order_hash(details)
                and details.observed_state in ("active","changes_requested"))

    @staticmethod
    def order_hash(details):
        return fingerprint_of([details.brief,details.revision,details.expected_kopecks,
                               [asdict(m) for m in details.messages],[asdict(a) for a in details.attachments]])

    def revoke(self):
        s = self.s
        if s.get("local"):
            self.db.write("UPDATE orders SET status='revision_required' WHERE id=? AND status NOT IN ('superseded','delivered')",
                          (s["local"],))
        if s.get("action"):
            self.db.write("UPDATE external_actions SET state='stale',changed_at=? WHERE id=? AND state IN ('approved','pending')",
                          (now(),s["action"]))
        s.pop("action",None)
        s.pop("order_question",None)
        s.pop("approved_scope",None)
        s.pop("next_node",None)
        s["note"]="Изменение условий. Согласовать заново"
        return "inbox"

    def stage_question(self, body):
        require(body.strip() and not has_credentials(body) and mask(body)==body,"Проверьте текст ответа")
        s=self.s
        s["action"]=self.market.stage_message("kwork","thread",s["thread"],body,incoming=s["history"][-1]["key"])
        return "message"

    async def advance(self, phase, address, deadline):
        s, db, a = self.s, self.db, self.a
        role={"scout":"Scout","sales":"Sales","finance":"Finance","plan":"Project Manager"}.get(phase)
        require(not role or not db.control_paused("role",role),"Пауза роли")
        if phase=="scout":
            cfg=db.settings()
            filters={"rubrics":cfg["scout_rubrics"],"show":"all"} if getattr(self.api,"supports_scout_filters",False) else {}
            async with scout_transport(self.api,**filters) as fetch:
                async for page,_,_ in walk_pages(self.api,min(10,cfg["scout_depth"]),a.stopped,fetch=fetch):
                    if any(p.platform=="kwork" and p.id==self.pid for p in page.projects):
                        break
                else:
                    s["note"]="Проект не найден в проверенной части ленты"
                    return phase
            card=await self.api.detail(self.pid)
            require((card.platform,card.id)==("kwork",self.pid),"Чужая карточка")
            ok,reason=eligible(card,cfg)
            require(ok,reason)
            db.upsert(card,viewed=True)
            db.verify_scout_detail(card)
            s["card"]=fingerprint(card)
            return "analyst"
        if phase in ("analyst","sales"):
            card=self.card()
            require(fingerprint(card)==s["card"],"Карточка изменилась")
            if phase=="analyst":
                key="kwork/"+self.pid
                report=(await a._assess({key:(card,None,None)}))[0]
                report.update(decision(a,card,report,owner_review=True))
                s["assessment"]=report
                return "sales"
            report=s["assessment"]
            if getattr(a.codex,"_quota_cache",False) is None:
                from .codex import require_subscription
                require_subscription(await a.codex.quota())
            report.update(decision(a,card,report,owner_review=True))
            if report["decision"]!="APPROVE":
                s["note"]=report["decision_reason"]
                return "analyst"
            a._save_analysis(card,{fingerprint(card,a._analyzer_version())},report,owner_review=True)
            offer=self.offer()
            require(offer and offer["status"]=="draft","Нет проверенного черновика")
            s["proposal"]={k:offer[k] for k in ("title","body","price","days")}
            return "offer"
        if phase=="inbox":
            offer=self.offer()
            require(offer["status"]=="sent" and all(offer[k]==v for k,v in s["proposal"].items()),
                    "Нет подтверждённого отклика по согласованным условиям")
            history=await self.dialogue(address)
            if not history or history[-1]["direction"]!="inbound" or history[-1]["key"]==s.get("answered"):
                return phase
            require(not has_credentials(encode(history)),"Проверьте переписку на приватные данные")
            s["history"]=history
            return "negotiate"
        if phase=="negotiate":
            if await self.dialogue()!=s["history"]:
                return self.revoke()
            require(not db.control_paused("role","Negotiator"),"Пауза Negotiator")
            card=self.card()
            require(fingerprint(card)==s["card"],"Исходная карточка изменилась")
            result=await self.worker.routes.negotiate(card.description,s["history"],proposal=s["proposal"])
            s["terms"]=result["confirmed_terms"]
            if result["questions"] or result["proposed_changes"] or not s["terms"]:
                body="\n".join(result["questions"]) or result["draft_answer"]
                return self.stage_question(body)
            return "order"
        if phase=="order":
            if await self.dialogue()!=s["history"]:
                return self.revoke()
            d=await self.refresh("order",address)
            require(d.observed_state in ("active","changes_requested") and d.brief.strip(),"Нет активного заказа")
            require(d.expected_kopecks==s["proposal"]["price"]*100,"Сверьте цену с предложением")
            binding=self.market.record("kwork","order",s["order"])
            require(binding["local_order"]==s.get("local"),"Заказ уже связан с другим исполнением")
            s["order_hash"]=self.order_hash(d)
            s["brief"]=d.brief
            s["messages"]=[asdict(m) for m in d.messages]
            s["files"]=[asdict(f) for f in d.attachments]
            require(not has_credentials(encode([s["brief"],s["messages"],s["files"]])),"Приватные данные в ТЗ")
            s["remote_revision"]=self.market.revision(binding)
            return "confirm"
        if phase in ("buyer","finance"):
            d=await self.refresh("order")
            if d.observed_state=="changes_requested" and phase=="buyer":
                return self.revoke()
            if d.observed_state not in ("accepted","closed"):
                return phase
            if phase=="buyer":
                return "finance"
            settled=db.query("SELECT state FROM market_settlements WHERE platform='kwork' AND order_id=?",(s["order"],))
            return "done" if settled and settled[0]["state"]=="confirmed" else phase
        if not await self.check_scope():
            return self.revoke()
        if phase=="confirm":
            require(deadline and datetime.fromisoformat(deadline).tzinfo and
                    datetime.fromisoformat(deadline)>datetime.fromisoformat(now()),"Укажите точный срок заказа с часовым поясом")
            s["deadline"]=deadline
            require(not db.control_paused("role","Negotiator"),"Пауза Negotiator")
            context={k:s[k] for k in ("history","proposal","terms","brief","files","messages","deadline")}
            review=await self.worker.routes.confirm_terms(dict(context,stage="order"))
            if not review["ready"] or review["blockers"]:
                s["note"]=str(review["blockers"])[:300]
                if not review["message"].strip():
                    return phase
                s["order_question"]=True
                return self.stage_question(review["message"])
            s["approved_scope"]=s["brief"]+"\nПодтверждённые условия:\n"+"\n".join(s["terms"])
            s["approved_scope"]+="\nВходящие сообщения. Учитывай только согласованные изменения:\n"+encode(
                [m for m in s["history"]+s["messages"] if m["direction"]=="inbound"])
            return "plan"
        if phase=="plan":
            return self.plan()
        if phase=="materials":
            row=self.local_scope()
            for item in s["files"]:
                action=self.market.stage_download("kwork",s["order"],item["key"])
                if self.market.actions.get(action)["state"]!="confirmed":
                    s["action"]=action
                    return "download"
            self.market.verify_order_inputs(row,s["remote_revision"])
            s["inputs"]=self.a.orders._input_manifest(self.a.orders.workspace(s["local"]))
            require(sorted(s["inputs"])==sorted("input/"+f["name"] for f in s["files"]),"Неверный комплект файлов")
            return "work"
        if phase=="work":
            return await self.work()
        if phase=="package":
            self.check_inputs()
            s["action"]=self.market.stage_delivery("kwork",s["order"])
            return "delivery"
        raise RuntimeError("Неизвестный шаг")

    def plan(self):
        s=self.s
        names=[f["name"] for f in s["files"]]
        brief=s["approved_scope"]
        require(not has_credentials(brief),"Требуется приватная проверка ТЗ")
        spec=execution_spec(self.a,brief,names)
        require(spec and not spec.get("web") and not spec.get("discover_sources")
                and spec["kind"] in ("intelligent","technical_project") and names,
                "Для этого ТЗ нет проверенного маршрута пошагового исполнения")
        key,rev=s["order"],s["remote_revision"]
        row=self.market.record("kwork","order",key)
        snapshot=self.db.query("SELECT snapshot FROM market_scope WHERE platform='kwork' AND remote_id=? AND revision=?",
                               (key,rev))[0]["snapshot"]
        revision=fingerprint_of([snapshot,s["history"],s["order_hash"],brief,s["deadline"],s.get("local")])
        local="trial-"+key+"-"+revision[:16]
        require(row["local_order"] in (s.get("local"),local),"Заказ уже связан с другим исполнением")
        spec.update(deadline=s["deadline"], revision=rev, trial_revision=revision,
                    negotiation=dict(original=s["brief"],revision=rev,confirmed_scope=brief,
                                     confirmation={"message":s["history"][-1]["key"]},proposal=s["proposal"]))
        root=self.a.orders.workspace(local)
        if self.db.query("SELECT 1 FROM orders WHERE id=? AND status='planned'",(local,)):
            require((root/"task.md").read_text(encoding="utf8")==brief and
                    json.loads((root/"requirements.json").read_text(encoding="utf8"))==spec,"Другая версия ТЗ")
        else:
            self.a.orders.create(local,brief,spec,replaces=s.get("local"))
        with self.db.connection(immediate=True) as db:
            changed=db.execute("""UPDATE market_records SET local_order=? WHERE platform='kwork' AND kind='order'
                           AND remote_id=? AND local_order IS ? AND EXISTS (SELECT 1 FROM market_revision_heads
                           WHERE platform='kwork' AND remote_id=? AND revision=?)""",
                           (local,key,row["local_order"],key,rev))
            require(changed.rowcount==1,"Заказ изменился при планировании")
            db.execute("INSERT OR REPLACE INTO market_order_revisions VALUES('kwork',?,?,?)",(key,rev,local))
        s.update(local=local,snapshot=snapshot,revision=revision,
                 hashes=[digest(root/f) for f in ("task.md","requirements.json")])
        return "materials"

    def check_inputs(self):
        s=self.s
        self.market.verify_order_inputs(self.local_scope(),s["remote_revision"])
        require(self.a.orders._input_manifest(self.a.orders.workspace(s["local"]))==s["inputs"],
                "Изменились файлы заказа")

    async def work(self):
        s=self.s
        self.check_inputs()
        try:
            result=await self.worker.run(s["local"])
        except RolePaused:
            if not self.worker.dag.upcoming:
                raise
            s["next_node"]=self.worker.dag.upcoming
            return "work"
        require(result.status=="qa_passed",result.message)
        self.check_inputs()
        self.a.orders.verified_delivery(s["local"])
        s.pop("next_node",None)
        return "package"

    async def write(self, phase, owner, history, acceptance, claimed_ticket):
        s,db=self.s,self.db
        if phase=="offer":
            item=self.offer()
            require(all(item[k]==v for k,v in s["proposal"].items()),"Изменился отклик")
            if item["status"] in ("sending","unknown"):
                db.finish_offer("kwork",self.pid,"unknown","Сверка истории",only_started=True)
                if await self.api.reconcile(self.pid) is True:
                    db.finish_offer("kwork",self.pid,"sent","Сверено по истории",only_started=True)
            elif (history or s.get("manual_offer")) and item["status"] in ("draft","approved"):
                s["manual_offer"]=True
                require(db.settings()["mode"]=="semi_auto","Нужен SEMI AUTO")
                if await self.api.reconcile(self.pid) is True:
                    db.write("UPDATE kwork_wallet SET needs_check=1 WHERE id=1")
                    db.finish_offer("kwork",self.pid,"sent","Ручной отклик владельца подтверждён историей")
                else:
                    s["note"]="В истории нет подтверждения. Не отправлять повторно"
            elif item["status"] in ("draft","approved") and not item["attempted_at"]:
                require(not db.control_paused("role","Sales"),"Пауза Sales")
                require(self.a.external_writes and db.settings()["mode"]=="semi_auto","Нужен SEMI AUTO")
                require(db.kwork_connects_available(),"Нет подтверждённых бесплатных коннектов")
                require(acceptance or db.settings()["mvp_verified"] and self.a.can_release("kwork","submit"),
                        "Нет общего допуска. Для выбранного отклика используйте --acceptance с --confirm")
                require(db.decide_offer("kwork",self.pid,True,self.a.stopped),"Отклик не одобрен")
                attempted=await self.a.send_one(project_id=self.pid,trial_ticket=claimed_ticket if acceptance else None)
                if not attempted and self.offer()["status"]=="approved":
                    s["note"]="Клик не подтверждён. Сверьте preflight, паузы, лимит откликов и доступные места"
                if acceptance and self.offer()["status"]=="sent":
                    from .kwork import Kwork
                    from .release import record_kwork_acceptance
                    if isinstance(self.api,Kwork) and db.query(
                            "SELECT 1 FROM kwork_wallet_uses WHERE project_id=? AND state='spent'",(self.pid,)):
                        record_kwork_acceptance(db,("submit",),self.pid)
            return "inbox" if self.offer()["status"]=="sent" else phase

        identity=s["action"]
        section="thread" if phase=="message" else "order"
        action=self.market.actions.get(identity)
        payload=action["payload"]
        require((action["platform"],action["kind"],action["target"],payload["section"])==
                ("kwork",phase,s[section],section),"Чужая операция")
        if section=="order":
            require(payload["order_id"]==s["local"] and payload["revision"]==s["remote_revision"],"Чужая версия")
        db.recover_action(identity)
        state=self.market.actions.get(identity)["state"]
        if state=="unknown":
            await self.market.reconcile_action(identity,details=await self.refresh(section))
        elif state in ("pending","approved"):
            if phase=="message":
                require(not db.control_paused("role","Negotiator"),"Пауза Negotiator")
                if s.get("order_question"):
                    if not await self.check_scope():
                        return self.revoke()
                elif await self.dialogue()!=s["history"]:
                    return self.revoke()
                def guard(baseline):
                    self.guard()
                    require(isinstance(baseline,list) and sorted(baseline)==sorted(m["key"] for m in s["history"]),
                            "Переписка изменилась перед ответом")
            else:
                if not await self.check_scope():
                    return self.revoke()
                def guard(_):
                    return self.check_inputs() if phase=="delivery" else self.local_scope()
                guard(None)
            require(owner and db.settings()["mode"]=="semi_auto" and self.a.external_writes,"Нужен владелец SEMI AUTO")
            if state=="pending":
                require(self.market.actions.decide(identity,True,owner),"Подтверждение истекло")
            await self.market.execute_approved(identity,acceptance=acceptance,expected_project=self.pid,scope_guard=guard)
        if self.market.actions.get(identity)["state"]!="confirmed":
            return phase
        if phase=="message":
            s.pop("order_question",None)
            s["answered"]=s["history"][-1]["key"]
        s.pop("action")
        return {"message":"inbox","download":"materials","delivery":"buyer"}[phase]


class TrialStore(Store):
    # A buyer's fee only applies to this isolated CLI process.
    fee=None

    def settings(self):
        cfg=super().settings()
        if self.fee is not None:
            cfg["confirmed_fee_pct"]=self.fee
        return cfg


async def run(args):
    from .main import STATE, STOP, ROOT, SKILLS, single_worker, read_config, Kwork, Codex, CODEX_SLOTS
    if args.command=="preflight":
        from .browser_profile import browser_profile
        from .codex import command, CodexError
        from .wasm import RUNTIME
        from playwright.async_api import async_playwright
        info=preflight(STATE)
        try:
            command()
            cli=True
        except CodexError:
            cli=False
        async with async_playwright() as pw:
            chromium=Path(pw.chromium.executable_path).is_file()
        return dict(info, local=dict(codex=cli, chromium=chromium, profile=browser_profile("chromium").path.is_dir(),
                    wasi=(RUNTIME/"dist/python.wasm").is_file(),
                    owner=read_config().get("TELEGRAM_OWNER_ID","").isdigit()))
    require(args.project and (STATE/"agency.sqlite3").is_file(),"Нужны ID проекта и существующая база")
    with single_worker(STATE):
        db=TrialStore(STATE/"agency.sqlite3")
        writes=args.command=="next" and bool(args.confirm) and not args.history
        operations=()
        if args.acceptance:
            rows=db.query("SELECT phase FROM step_trials WHERE project=? AND ticket=?",(args.project,args.ticket))
            require(writes and rows and rows[0]["phase"] in WRITES,"Нет действия для приёмки")
            phase=rows[0]["phase"]
            operations=(WRITES[phase],) + (("upload_order_file",) if phase=="delivery" else ())
        permit=permits_kwork(db,STOP,modes={"dry_run","semi_auto"},writes=writes,acceptance=operations)
        api=Kwork(browser="chromium",permit=permit,require_authenticated=True,connect_budget=db.kwork_connects_available,
                  update_connects=db.check_observed_kwork_connects)
        model=Codex(SKILLS,concurrency=db.settings()["max_ai_concurrency"],slot_dir=CODEX_SLOTS)
        orders=OrderExecutor(ROOT/"orders",db)
        worker=IntelligentOrders(orders,model,None,STATE/"local-tool-library",semi_auto=True)
        a=Agency(db,[api],model,STOP,orders,worker,external_writes=writes,allow_full_auto=False)
        trial=Trial(a,args.project)
        if args.command=="log":
            return [dict(r) for r in db.query("SELECT * FROM step_log WHERE project=? ORDER BY id",(args.project,))]
        if args.command=="start":
            require(args.fee is not None or db.settings()["confirmed_fee_pct"] is not None,
                    "Сначала подтвердите комиссию для пары в --fee")
            trial.start(args.fee)
            if args.semi_auto:
                db.update(mode="semi_auto")
        status=trial.status()
        if args.command in ("status","start"):
            return status
        if args.command=="arm":
            trial.guard()
            require(status["phase"] not in TERMINAL and args.ticket==status["ticket"],"Шаг неактуален")
            db.update(mode="semi_auto")
            return trial.status()
        if args.command=="cancel":
            return await trial.step(args.ticket,cancel=True)
        require(args.live,"Для обращения к площадке нужен явный --live")
        db.fee=trial.s.get("fee")
        trial.guard()
        require(status["ticket"]==args.ticket,"Шаг неактуален")
        if args.command=="watch":
            require(status["phase"] in ("inbox","buyer","finance"),"Наблюдение только на этапе ожидания")
            for i in range(args.polls):
                if i:
                    await asyncio.sleep(60)
                result=await trial.step(args.ticket,address=args.address)
                if result["phase"]!=status["phase"]:
                    return result
                args.ticket=result["ticket"]
            return result
        if status["phase"] in ("analyst","sales","offer","plan","work") and not args.history:
            from .wasm import PythonGuest
            worker.guest=PythonGuest(fuel=120_000_000_000)
        return await trial.step(args.ticket,address=args.address,deadline=args.deadline,confirm=args.confirm,
                                owner=int(read_config().get("TELEGRAM_OWNER_ID") or 0),
                                history=args.history,acceptance=args.acceptance)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=["preflight","start","status","arm","next","watch","log","cancel"])
    parser.add_argument("project",nargs="?")
    parser.add_argument("--ticket")
    parser.add_argument("--live",action="store_true")
    parser.add_argument("--semi-auto",action="store_true",help="При start включить SEMI AUTO в настройках")
    parser.add_argument("--fee",type=int,choices=range(101),metavar="PERCENT")
    parser.add_argument("--confirm")
    parser.add_argument("--history",action="store_true",help="Только сверка ручного отклика по истории")
    parser.add_argument("--acceptance",action="store_true",help="Разовая приёмка выбранного отклика или операции заказа")
    parser.add_argument("--deadline")
    parser.add_argument("--address")
    parser.add_argument("--polls",type=int,default=5)
    args=parser.parse_args()
    if (args.history or args.acceptance or args.confirm) and args.command!="next":
        parser.error("Подтверждение доступно только в next")
    if not 1<=args.polls<=60 or (args.semi_auto or args.fee is not None) and args.command!="start":
        parser.error("Проверьте параметры start и число опросов 1..60")
    try:
        print(json.dumps(asyncio.run(run(args)),ensure_ascii=False,indent=2))
    except (RuntimeError,ValueError,OSError,sqlite3.Error) as exc:
        parser.exit(1,mask(str(exc))[:400]+"\nПовторно запросите status.\n")


if __name__=="__main__":
    main()
