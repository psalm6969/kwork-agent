"""Dependency-aware runtime task execution."""
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from graphlib import TopologicalSorter
import json
from uuid import uuid4

from .codex import CodexError, CodexLimitError
from .store import now
from .privacy import evidence, mask


ORDER_SCOPE = ContextVar("order_budget",default=None)
TASK_SCOPE = ContextVar("agent_task_scope", default=None)


class RolePaused(RuntimeError):
    pass
ROLES = {
    "CEO": ("Маршрутизация заказов", "python"), "Scout": ("Поиск проектов", "python"),
    "Analyst": ("Оценка выполнимости", "gpt-6-luna"), "Sales": ("Подготовка отклика", "gpt-6-luna"),
    "Negotiator": ("Диалог и изменения условий", "gpt-6-luna"),
    "Project Manager": ("План и зависимости заказа", "gpt-6-luna"),
    "Research": ("Поиск и подтверждение источников", "python / gpt-6-luna"),
    "Developer": ("Изолированные скрипты", "gpt-6.2-sol"), "Data": ("Обработка данных в WASI", "python"),
    "BI": ("Метрики, модели и отчётность", "gpt-6.2-sol"),
    "System Analyst": ("Требования, данные и API", "gpt-6.2-sol"),
    "QA": ("Независимая приёмка", "python / gpt-6-luna"), "Finance": ("Учёт оплат", "python"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_registry (role TEXT PRIMARY KEY, specialization TEXT NOT NULL, model TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dag_tasks (
 workflow TEXT NOT NULL, node TEXT NOT NULL, role TEXT NOT NULL, dependencies TEXT NOT NULL, state TEXT NOT NULL,
 latest_run TEXT, PRIMARY KEY(workflow,node)
);
CREATE TABLE IF NOT EXISTS dag_runs (
 id TEXT PRIMARY KEY, workflow TEXT NOT NULL, node TEXT NOT NULL, role TEXT NOT NULL, started_at TEXT NOT NULL,
 ended_at TEXT, state TEXT NOT NULL, inputs TEXT NOT NULL, result TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS order_spend(
 run_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, revision TEXT NOT NULL, role TEXT NOT NULL, admitted TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS order_spend_revision ON order_spend(order_id,revision);
CREATE TABLE IF NOT EXISTS codex_runs (
 id TEXT PRIMARY KEY, task_run TEXT, model TEXT NOT NULL, effort TEXT NOT NULL, prompt TEXT NOT NULL, schema TEXT NOT NULL,
 pid INTEGER, thread_id TEXT, started_at TEXT, ended_at TEXT, exit_code INTEGER, usage TEXT, result TEXT,
 state TEXT NOT NULL
);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


class RuntimeJournal:
    def __init__(self, store):
        self.store = store
        with store.connection() as db:
            db.executescript(SCHEMA)
            db.executemany("INSERT OR REPLACE INTO agent_registry VALUES (?,?,?)", ((role, *info) for role, info in ROLES.items()))

    def _reserve(self, db, key, order_id, revision, budget):
        row = db.execute("SELECT role FROM dag_runs WHERE id=?", (TASK_SCOPE.get(),)).fetchone()
        role = row[0] if row else "unassigned"
        if budget:
            if (not isinstance(budget,dict) or set(budget)-{"calls","tokens","seconds"} or
                    any(type(n) is not int or n<=0 for n in budget.values())):
                raise CodexError("Invalid order budget")
            previous = db.execute("""SELECT s.admitted,c.state,c.usage FROM order_spend s
                JOIN codex_runs c ON c.id=s.run_id WHERE s.order_id=? AND s.revision=?
                ORDER BY admitted""",(order_id,revision)).fetchall()
            if "calls" in budget and len(previous)+(role!="QA")>=budget["calls"]:
                raise CodexError("Order call budget or QA reserve reached")
            if "seconds" in budget and previous and (datetime.fromisoformat(now())-
                    datetime.fromisoformat(previous[0][0])).total_seconds()>=budget["seconds"]:
                raise CodexError("Order time budget reached")
            if "tokens" in budget:
                spent=0
                for _,state,raw in previous:
                    usage=json.loads(raw or "{}")
                    count=usage.get("totalTokens")
                    if count is None and "input_tokens" in usage and "output_tokens" in usage:
                        count=usage["input_tokens"]+usage["output_tokens"]
                    if state!="done" or usage.get("incomplete") or type(count) is not int or count<0:
                        raise CodexError("Cannot share an unconfirmed token balance")
                    spent+=count
                if spent>=budget["tokens"]:
                    raise CodexError("Order token budget reached")
        db.execute("INSERT INTO order_spend VALUES(?,?,?,?,?)",(key,order_id,revision,role,now()))

    def codex_context(self, model, effort, prompt, schema, daily=None):
        key = uuid4().hex
        with self.store.connection(immediate=True) as db:
            scope = ORDER_SCOPE.get()
            if scope:
                self._reserve(db,key,*scope)
            if not self.store.simulation:
                retention = self.store._settings(db)["journal_retention_days"]
                boundary = (datetime.fromisoformat(now()) - timedelta(days=max(1, retention))).isoformat(timespec="microseconds")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("""UPDATE codex_runs SET prompt='{}', schema='{}', result=NULL WHERE ended_at<?
                              AND json_valid(prompt) AND json_extract(prompt,'$.source')='minimal_v2'""", (boundary,))
                prompt, schema_text = evidence(prompt), evidence(schema)
            else:
                schema_text = encode(schema)
            db.execute("INSERT INTO codex_runs(id,task_run,model,effort,prompt,schema,state) VALUES(?,?,?,?,?,?,'starting')",
                       (key, TASK_SCOPE.get(), model, effort, prompt, schema_text))
        return key

    def codex_update(self, key, **fields):
        permitted = {"pid", "thread_id", "started_at", "ended_at", "exit_code", "usage", "result", "state"}
        if not fields or fields.keys() - permitted:
            raise ValueError("Invalid Codex trace fields")
        if not self.store.simulation and "result" in fields and fields["result"] is not None:
            fields["result"] = evidence(fields["result"])
        sql = ",".join(f"{field}=?" for field in fields)
        self.store.write(f"UPDATE codex_runs SET {sql} WHERE id=?", (*fields.values(), key))

    def agents(self):
        return self.read_agents(self.store)

    @staticmethod
    def read_agents(store):
        return store.query("""SELECT registry.role,registry.specialization,coalesce(proc.model,registry.model) AS model,
            run.workflow,run.node,run.started_at,run.ended_at,proc.pid,proc.thread_id,
            round((julianday(coalesce(run.ended_at,'now'))-julianday(run.started_at))*86400,2) AS elapsed_seconds,
            coalesce(run.state,'idle') AS state FROM agent_registry registry LEFT JOIN dag_runs run ON run.role=registry.role
            AND (run.state='running' OR run.id=(SELECT id FROM dag_runs WHERE role=registry.role ORDER BY started_at DESC LIMIT 1))
            LEFT JOIN codex_runs proc ON proc.id=(SELECT id FROM codex_runs WHERE task_run=run.id ORDER BY started_at DESC LIMIT 1)
            ORDER BY registry.role,run.started_at""")


@dataclass(frozen=True)
class Node:
    key: str
    role: str
    run: object
    depends: tuple = ()
    context: object = None


class TaskDAG:
    def __init__(self, journal):
        self.journal = journal

    async def execute(self, workflow, nodes):
        graph = {node.key: node for node in nodes}
        if len(graph) != len(nodes) or any(set(node.depends) - graph.keys() for node in nodes):
            raise ValueError("DAG contains duplicate or unknown tasks")
        tuple(TopologicalSorter({key: node.depends for key, node in graph.items()}).static_order())
        store = self.journal.store
        with store.connection(immediate=True) as db:
            for key, node in graph.items():
                identity = (node.role, encode(node.depends))
                old = db.execute("SELECT role,dependencies FROM dag_tasks WHERE workflow=? AND node=?", (workflow, key)).fetchone()
                if old and tuple(old) != identity:
                    raise ValueError("DAG changed for an existing workflow")
                db.execute("INSERT OR IGNORE INTO dag_tasks(workflow,node,role,dependencies,state) VALUES(?,?,?,?,'queued')",
                           (workflow, key, *identity))
                db.execute("UPDATE dag_runs SET state='interrupted' WHERE workflow=? AND node=? AND state='running'",
                           (workflow, key))
        found = store.query("""SELECT task.node, run.result FROM dag_tasks task JOIN dag_runs run ON run.id=task.latest_run
            WHERE task.workflow=? AND task.state='done'""", (workflow,))
        outputs = {row["node"]: json.loads(row["result"]) for row in found if row["node"] in graph}
        pending = graph.keys() - outputs.keys()
        running, failed = {}, {}
        try:
            while pending or running:
                for key in sorted(pending):
                    node = graph[key]
                    deps = set(node.depends)
                    if deps & failed.keys():
                        failed[key] = None
                        pending.remove(key)
                        store.write("UPDATE dag_tasks SET state='blocked' WHERE workflow=? AND node=?", (workflow, key))
                    elif deps <= outputs.keys() and not store.control_paused("role", node.role):
                        pending.remove(key)
                        process = asyncio.create_task(self._run(workflow, node, {k: outputs[k] for k in node.depends}))
                        running[process] = key
                if not running:
                    if pending and not any(set(graph[key].depends) & failed.keys() for key in pending):
                        if failed:
                            break
                        raise RolePaused("Ожидание возобновления приостановленной роли")
                    continue
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for process in done:
                    key = running.pop(process)
                    try:
                        outputs[key] = process.result()
                    except Exception as exc:
                        failed[key] = exc
        finally:
            if running:
                for process in running:
                    process.cancel()
                await asyncio.gather(*running, return_exceptions=True)
        if failed:
            raise next(error for error in failed.values() if error is not None)
        return outputs

    async def _run(self, workflow, node, inputs):
        store = self.journal.store
        key = uuid4().hex
        payload = {"context": node.context, "dependencies": inputs}
        context = encode(payload) if store.simulation else evidence(payload)
        with store.connection(immediate=True) as db:
            db.execute("INSERT INTO dag_runs(id,workflow,node,role,started_at,state,inputs) VALUES(?,?,?,?,?,'running',?)",
                       (key, workflow, node.key, node.role, now(), context))
            db.execute("UPDATE dag_tasks SET latest_run=?,state='running' WHERE workflow=? AND node=?",
                       (key, workflow, node.key))
        token = TASK_SCOPE.set(key)
        result = error = None
        state = "failed"
        try:
            value = await node.run(inputs)
            result = encode(value)
            state = "done"
            return value
        except asyncio.CancelledError:
            state = "interrupted"
            raise
        except CodexLimitError as exc:
            state = "waiting_quota"
            error = str(exc)[:400]
            raise
        except Exception as exc:
            error = str(exc)[:400]
            raise
        finally:
            TASK_SCOPE.reset(token)
            with store.connection(immediate=True) as db:
                db.execute("UPDATE dag_runs SET ended_at=?,state=?,result=?,error=? WHERE id=?",
                           (now(), state, result, error, key))
                db.execute("UPDATE dag_tasks SET state=? WHERE workflow=? AND node=?", (state, workflow, node.key))
