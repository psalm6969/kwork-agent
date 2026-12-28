"""Read-only summaries of Sandbox traces. Unknown counters stay null."""
from datetime import datetime
import json


def seconds(start,end):
    if start and end:
        return round((datetime.fromisoformat(end)-datetime.fromisoformat(start)).total_seconds(),3)


def summarize(db):
    calls = []
    for row in db.execute("""SELECT c.*,d.workflow,d.role,d.node FROM codex_runs c
                             LEFT JOIN dag_runs d ON c.task_run=d.id ORDER BY c.started_at,c.id"""):
        usage = json.loads(row["usage"] or "{}")
        routing = usage.get("routing")
        role = row["role"]
        if routing == "discovery":
            role = "Research"
        elif not role and '"projects"' in row["schema"]:
            role = "Analyst/Sales"
        tokens = {label:usage.get(a,usage.get(b)) for label,a,b in (
            ("input","inputTokens","input_tokens"),("output","outputTokens","output_tokens"),
            ("cached","cachedInputTokens","cached_input_tokens"))}
        calls.append(dict(role=role,workflow=row["workflow"],task=row["node"],routing=routing,
                          requested=row["model"],effort=row["effort"],actual=usage.get("actual_model"),
                          actual_effort=usage.get("actual_effort"),session=row["thread_id"],pid=row["pid"],
                          start=row["started_at"],end=row["ended_at"],state=row["state"],
                          seconds=seconds(row["started_at"],row["ended_at"]),tools=usage.get("tool_calls"),
                          http_attempts=usage.get("http_attempts"),tool_text_bytes=usage.get("tool_text_bytes"),**tokens))
    def total(key):
        if all(c[key] is not None for c in calls):
            return sum(c[key] for c in calls)
    plans = [json.loads(r["result"]) for r in db.execute(
        "SELECT result FROM dag_runs WHERE workflow LIKE '%/plan' AND state='done' AND result IS NOT NULL")]
    buyers = [dict(r) for r in db.execute("SELECT case_id,revision,stage FROM sandbox_session")]
    count = len(buyers)
    accepted = sum(b["stage"]=="accepted" for b in buyers)
    orders = [dict(r) for r in db.execute("SELECT id,status FROM orders")]
    start,end = db.execute("SELECT min(created_at),max(created_at) FROM events").fetchone()
    tokens = total("input")+total("output") if None not in (total("input"),total("output")) else None
    return dict(calls=calls,model_calls=len(calls),tokens=tokens,cached=total("cached"),
                orders=orders,order_success_rate=accepted/len(orders) if orders and len(orders)==count else None,
                timeline=[dict(r) for r in db.execute("SELECT created_at,label FROM events ORDER BY id")],
                first_attempt_success=None,repeatability=None,
                observed_tool_calls=sum(c["tools"] or 0 for c in calls),elapsed_event_seconds=seconds(start,end),
                observed_http_attempts=sum(c["http_attempts"] or 0 for c in calls),
                workers=[job for plan in plans if isinstance(plan,dict) for job in plan.get("workers",[])],
                statuses=buyers,accepted_per_listing=accepted/count if count else None,
                tokens_per_accepted=tokens/accepted if accepted and tokens is not None else None,
                corrections=sum(max(0,b["revision"]-1) for b in buyers),
                manual_interventions=None,fully_autonomous_rate=None,false_acceptance_rate=None,
                qa=[dict(row) for row in db.execute("SELECT workflow,node,state FROM dag_runs WHERE role='QA'")])
