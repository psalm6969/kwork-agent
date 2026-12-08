"""Live Sandbox acceptance of parallel calls, with recorded subprocess identities."""
from datetime import datetime
import json

from .agent_routes import AgentRoutes
from .codex import CODEX_SLOTS, Codex
from .dag import Node, RuntimeJournal, TaskDAG
from .engine import Agency
from .intelligent import write_json
from .orders import OrderExecutor
from .store import Store


def proof(store):
    calls = store.query("""SELECT run.workflow,run.node,run.role,proc.id,proc.pid,proc.thread_id,proc.started_at,proc.ended_at,
        proc.model,proc.usage,proc.state FROM codex_runs proc JOIN dag_runs run ON run.id=proc.task_run ORDER BY proc.started_at""")
    overlap = []
    for i, left in enumerate(calls):
        for right in calls[i+1:]:
            if any(call["state"] != "done" or not call["pid"] or not call["thread_id"] or not call["ended_at"]
                   for call in (left, right)) or left["pid"] == right["pid"] or left["thread_id"] == right["thread_id"]:
                continue
            start = max(left["started_at"], right["started_at"])
            end = min(left["ended_at"], right["ended_at"])
            seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
            if seconds > 0:
                overlap.append({"left": left["id"], "right": right["id"], "seconds": seconds,
                                "same_order": left["workflow"] == right["workflow"]})
    return {"calls": calls, "overlaps": overlap,
            "within_order_proven": any(pair["same_order"] for pair in overlap),
            "across_orders_proven": any(not pair["same_order"] for pair in overlap)}


async def run_parallel(root, skills, cap=3):
    store = Store(root / "sandbox.sqlite3", simulation=True)
    store.update(mode="sandbox", daily_ai=3)
    journal = RuntimeJournal(store)
    store.recover()
    if store.settings()["ai_paused_until"]:
        from .store import now
        if store.settings()["ai_paused_until"] > now():
            return {**proof(store), "waiting_quota": store.settings()["ai_paused_until"]}
    coder = Codex(skills, journal=journal, concurrency=cap, slot_dir=CODEX_SLOTS,
                  daily_limit=lambda: store.settings()["daily_ai"])
    roles = AgentRoutes(coder)
    orders = OrderExecutor(root / "orders", store)

    class SandboxIntellectualProbe:
        async def run(self, order_id):
            home = orders.workspace(order_id)
            brief = (home / "task.md").read_text(encoding="utf-8")
            history = [{"role": "customer", "message": "Срок два дня."},
                       {"role": "customer", "message": "Добавьте к Excel отдельную вкладку по возвратам. Срок сохраняется."}]

            async def summarize(inputs):
                return {"ready_for_manual_review": True, "handoff": sorted(inputs)}

            agents = [Node("acceptance", "QA", lambda _: roles.acceptance(brief, ["data.csv"]), context=brief)]
            if order_id == "parallel-sales":
                agents.append(Node("negotiation", "Negotiator", lambda _: roles.negotiate(brief, history), context=history))
            agents.append(Node("handoff", "CEO", summarize, tuple(node.key for node in agents)))
            data = await TaskDAG(journal).execute(order_id, agents)
            report = home / "output" / "handoff.json"
            write_json(report, data)
            return orders.result(order_id, "qa_passed", report, None, "Sandbox DAG test completed")

    agency = Agency(store, [], orders=orders, intelligent=SandboxIntellectualProbe())
    for key, brief in (("parallel-sales", "Excel по продажам и возвратам за март с итогами по SKU в рублях."),
                       ("parallel-stock", "Excel с остатками по складам. Исключить дубликаты SKU, сохранить необработанные строки.")):
        if not orders.workspace(key).exists():
            orders.create(key, brief, {"kind": "intelligent"})
            agency.enqueue_order(key)
    await agency.process_batch()
    result = {**proof(store), "orders": store.query("SELECT id,status FROM orders ORDER BY id"),
              "queue": store.query("SELECT kind,state,available_at FROM tasks"), "ai_concurrency": cap}
    write_json(root / "parallel-evidence.json", result)
    print(json.dumps(result, ensure_ascii=False))
    return result
