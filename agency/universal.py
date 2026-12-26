"""Order-local Developer orchestration. Only the supervisor can submit a DAG."""
import asyncio
from contextlib import AsyncExitStack
from graphlib import TopologicalSorter

from .app_session import Session
from .codex import CodexError, authorize, object_schema, route
from .dag import Node
from .discovery import discover, verify_hits
from .intelligent import fingerprint_of
from .platform import drain_thread
from .project_flow import PATCH, TEXT
from .project_runtime import RASTER, edit, safe
from .wasm import GuestError
from .web_qa import PLAN as BROWSER
from .workspace import perform

TIERS = [route("simple"), ("gpt-6-luna","medium"), route("analysis"),
         route("execution"), route("complex"), ("gpt-6.3-astra","medium"), ("gpt-6.3-astra","high")]
SKILLS = ("order-execution", "data-quality-check", "system-analysis", "bi-analytics")
STRINGS = {"type":"array", "items":TEXT}
PLAN = object_schema({"criteria":STRINGS, "strategy":TEXT, "workers":{"type":"array",
    "items":object_schema({"specialty":TEXT,"assignment":TEXT,"paths":STRINGS,
        "depends":{"type":"array","items":{"type":"integer"}},
        "tier":{"type":"integer"}, "justification":TEXT, "skills":STRINGS})}})
ACTION = object_schema({**PATCH["properties"], **BROWSER["properties"], "finish":{"type":"boolean"}})


def validate_plan(plan):
    jobs = plan["workers"]
    if not plan["criteria"] or len(jobs) > 8:
        raise CodexError("Missing criteria or excessive fanout")
    owners = set()
    for job in jobs:
        tier = job["tier"]
        if (type(tier) is not int or not 0 <= tier < len(TIERS)
                or tier > 2 and not job["justification"].strip()
                or set(job["skills"]) - set(SKILLS)
                or any(type(d) is not int or not 0 <= d < len(jobs) for d in job["depends"])):
            raise CodexError("Invalid worker policy")
        authorize(*TIERS[tier])
        for path in job["paths"]:
            path = safe(path).casefold()
            if path in owners:
                raise CodexError("Overlapping worker writes")
            owners.add(path)
    return tuple(TopologicalSorter({i:j["depends"] for i,j in enumerate(jobs)}).static_order())


def changes(base, tree):
    return [{"path":p,"text":tree.get(p,""),"delete":p not in tree}
            for p in sorted(tree.keys() | base.keys()) if tree.get(p) != base.get(p)]


def public_tree(tree):
    return {p:"[image]" if p.endswith(RASTER) else t for p,t in tree.items()}


async def guarded(awaitable, guard):
    task = asyncio.create_task(awaitable)
    try:
        while not task.done():
            guard()
            await asyncio.wait({task}, timeout=.5)
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def develop(worker, key, brief, tree, feedback, guard, *, public_topic=None):
    """The topic is separately supplied public metadata, never derived from private files."""
    model, runtime, dag = worker.model, worker.project_runtime, worker.dag
    if not worker.store.simulation or model.journal.store is not worker.store:
        raise CodexError("Unverified provider rerouting: simulation only")
    guard()
    root = key + "/universal-v1/" + fingerprint_of([brief, tree, feedback, public_topic, TIERS])
    async def once(name, fn, role="Developer"):
        guard()
        result = await dag.execute(root+"/"+name, [Node("step",role,fn)])
        guard()
        return result["step"]

    sources = {}
    if public_topic:
        async def search(_):
            return await guarded(discover(model, public_topic), guard)
        hits = await once("search",search,"Research")
        async def verify(_):
            evidence = await drain_thread(verify_hits, hits["sources"], guard)
            if not evidence:
                raise CodexError("No independently matched quotations")
            return evidence
        sources = await once("verify",verify,"Research")

    context = {"brief":brief,"tools":runtime.tools,"files":public_tree(tree),
               "feedback":feedback,"public_evidence":sources}
    async with AsyncExitStack() as stack:
        lead = None
        async def supervisor():
            nonlocal lead
            if lead is None:
                lead = await stack.enter_async_context(Session(model,route("execution"),guard,"orchestrate").open())
            return lead

        async def plan_step(_):
            result = await guarded((await supervisor()).ask({**context,"tiers":dict(enumerate(TIERS)),
                "skills":SKILLS,"task":"Set acceptance criteria and select technologies. Work alone "
                "(workers=[]) unless splitting is useful. Otherwise assign non-overlapping exact file paths, "
                "zero-based dependency indices, specialty, lowest sufficient tier index and complexity rationale. "
                "Use tiers 5-6 only for exceptional engineering complexity. Max 8 workers."}, PLAN), guard)
            validate_plan(result)
            return result

        plan = await once("plan",plan_step)
        order = validate_plan(plan)
        jobs = plan["workers"]

        async def loop(label, base, job, session_factory, initial):
            current, history = initial, []
            skills = [(model.skills_root / name / "SKILL.md").read_text(encoding="utf8")[:6000]
                      for name in job.get("skills",[]) if (model.skills_root/name/"SKILL.md").is_file()]
            for step in range(8):
                async def propose(_):
                    session = await session_factory()
                    action = await guarded(session.ask({**context,"files":public_tree(current),"plan":plan,
                        "assignment":job,"skills":skills,"previous":history[-2:],
                        "task":"Implement and test. Return complete edits and up to 3 argv commands "
                        "with stdin. Optional cases run local browser assertions. Only assigned paths "
                        "for workers. Empty edits allowed. finish=true includes reproducible final tests."}, ACTION),guard)
                    if label != "lead" and any(e["path"] not in job["paths"] for e in action["edits"]):
                        raise CodexError("Write outside assignment")
                    return action
                prefix = f"{label}/{step}/" + fingerprint_of([current,history])
                act = await once(prefix+"/proposal",propose)
                async def execute(_):
                    try:
                        candidate, report = await perform(runtime,current,act,guard)
                        return {"edits":changes(current,candidate),"report":report}
                    except (GuestError, KeyError) as exc:
                        return {"edits":[],"error":str(exc)[:400]}
                result = await once(prefix+"/run",execute)
                if result["edits"]:
                    current = edit(current,result["edits"])
                history.append({k:v for k,v in result.items() if k!="edits"})
                if (act["finish"] and act["commands"] and "report" in result
                        and all(c["exit"] == 0 for c in result["report"]["commands"])):
                    return {**{k:act[k] for k in PATCH["properties"]},"edits":changes(base,current)}
                if step and history[-1] == history[-2] and not result["edits"]:
                    raise CodexError("No progress")
            raise CodexError("Developer repair budget exhausted")

        quota = await model.quota()
        remaining = min((100-v["used_percent"] for v in quota.get("quota",{}).values()),default=0)
        slots = asyncio.Semaphore(1 if remaining < 10 else model.concurrency)

        ancestors = {}
        for i in order:
            ancestors[i] = set(jobs[i]["depends"])
            for parent in jobs[i]["depends"]:
                ancestors[i].update(ancestors[parent])

        def specialist(i):
            job = jobs[i]
            async def work(inputs):
                async with slots, AsyncExitStack() as local:
                    session = None
                    async def acquire():
                        nonlocal session
                        if session is None:
                            session = await local.enter_async_context(Session(
                                model,TIERS[job["tier"]],guard,job["justification"]).open())
                        return session
                    inherited = [e for part in inputs.values() for e in part["edits"]]
                    base = edit(tree,inherited) if inherited else tree
                    return await loop(str(i),base,job,acquire,base)
            return Node(str(i),"Developer",work,tuple(map(str,sorted(ancestors[i]))),context=job)

        parts = await dag.execute(root+"/workers",[specialist(i) for i in order]) if jobs else {}
        merged = [e for i in order for e in parts[str(i)]["edits"]]
        return await loop("lead",tree,{"integrate":True},supervisor,edit(tree,merged) if merged else tree)
