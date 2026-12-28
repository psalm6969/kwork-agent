"""Order-local Developer orchestration. Only the supervisor can submit a DAG."""
import asyncio
import json
import re
from contextlib import AsyncExitStack
from graphlib import TopologicalSorter

from .app_session import Session
from .codex import CodexError, authorize, object_schema, route
from .dag import Node
from .toolbox import Toolbox
from .intelligent import fingerprint_of

from .project_flow import PATCH, TEXT
from .project_runtime import RASTER, edit, safe
from .wasm import GuestError

from .workspace import perform

TIERS = [route("simple"), ("gpt-6-luna","medium"), route("analysis"),
         route("execution"), route("complex"), ("gpt-6.3-astra","medium"), ("gpt-6.3-astra","high")]
SKILLS = ("order-execution", "data-quality-check", "system-analysis", "bi-analytics",
          "b2b-lead-research", "resource-management")
STRINGS = {"type":"array", "items":TEXT}
PLAN = object_schema({"criteria":STRINGS, "strategy":TEXT, "workers":{"type":"array",
    "items":object_schema({"specialty":TEXT,"assignment":TEXT,"paths":STRINGS,
        "depends":{"type":"array","items":{"type":"integer"}},
        "tier":{"type":"integer"}, "justification":TEXT, "skills":STRINGS})}})
ACTION = object_schema({"summary":TEXT, "limitations":TEXT,
                        "commands":PATCH["properties"]["commands"], "finish":{"type":"boolean"}})


def escalation(job, feedback):
    tier = job["tier"]
    if tier <= 2:
        return True
    reason = job["justification"].lower()
    words = set(re.findall(r"[^\W\d_]{4,}",reason))
    if len(words) < 4:
        return False
    if tier < 5:
        return True
    # Require a substantive explanation plus independently observable scope or prior failure.
    hard = len(job["paths"]) > 1 or bool(job["depends"])
    retry = bool(feedback.get("last"))
    if tier == 6:
        # A plan cannot manufacture evidence of an actual failed run in the supervisor.
        if "last" in feedback:
            last = feedback["last"]
            failed = last.get("failure") if isinstance(last,dict) else None
            affected = [p for p in job["paths"] if p.casefold() in reason]
            if not failed or len(affected)<2 or str(failed).casefold() not in reason:
                return False
        if not re.search(r"concurrent|transaction|race condition|atomic|deadlock|locking|конкурент|транзакц|блокиров|атомар",reason):
            return False
    risk = re.search("risk|loss|corrupt|uncertain|ambig|failure|integrity|race|риск|потер|искаж|неяс|неопредел|ошиб|целост",reason)
    return bool((hard or retry) and risk and len(words) >= (10 if tier==6 else 6))


def validate_plan(plan,feedback=None):
    jobs = plan["workers"]
    if not plan["criteria"] or len(jobs) > 8:
        raise CodexError("Missing criteria or excessive fanout")
    owners = set()
    for job in jobs:
        tier = job["tier"]
        if (type(tier) is not int or not 0 <= tier < len(TIERS)
                or not escalation(job, feedback or {})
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
    return {p:"[image]" if p.endswith(RASTER) else f"{len(t)} chars" for p,t in tree.items()}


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


async def consult(worker, brief):
    """Optional feasibility advice on a cleared public brief, with no tools or workspace."""
    from .privacy import has_credentials
    if not (worker.store.simulation and worker.universal and worker.public_research
            and worker.model.journal.store is worker.store and not has_credentials(brief)):
        raise CodexError("Consultation requires a public Sandbox brief")
    schema = object_schema({"blockers":STRINGS,"unknowns":STRINGS,"checks":STRINGS})
    context = {"brief":brief[:3500],"facilities":worker.project_runtime.tools,
               "task":"Assess feasibility only. List confirmed blockers, unknowns and cheap checks. "
                      "Do not execute, delegate, research, quote a price or approve a bid."}
    async def review(_):
        session = Session(worker.model,route("analysis"),worker.model.guard,"Read-only feasibility")
        async with session.open():
            return await guarded(session.ask(context,schema),worker.model.guard)
    key = "consult/"+fingerprint_of(context)
    return (await worker.dag.execute(key,[Node("advice","Developer",review,context=context)]))["advice"]


async def develop(worker, key, brief, tree, feedback, guard, *, public_topic=None):
    """Only trusted callers may mark an order as public for network tools."""
    model, runtime, dag = worker.model, worker.project_runtime, worker.dag
    if not worker.store.simulation or model.journal.store is not worker.store:
        raise CodexError("Unverified provider rerouting: simulation only")
    guard()
    # A single cleared topic does not authorize free-form queries based on private files.
    public = getattr(worker,"public_research",False) is True
    root = key + "/universal-v2/" + fingerprint_of([brief, tree, feedback, public_topic, public, TIERS])
    async def once(name, fn, role="Developer"):
        guard()
        result = await dag.execute(root+"/"+name, [Node("step",role,fn)])
        guard()
        return result["step"]

    context = {"brief":brief,"tools":runtime.tools.split("Each starts fresh")[0] +
               " Terminal persists within your session. Offline /wheels contains idna and semver. "
               "Final checks run in fresh containers without installed dependencies.",
               "files":public_tree(tree),
               "feedback":feedback,"public_search":public,"suggested_topic":public_topic}
    archive = None
    if public or public_topic:
        from .source_archive import SourceArchive
        archive = SourceArchive(worker.store,key.split("/universal-attempt/")[0])
    def tools(base):
        return Toolbox(runtime,base,guard,model,SKILLS,public,public_topic,archive=archive)
    async def open_session(scope,pair,reason,box):
        session = Session(model,pair,guard,reason)
        session.tools = box
        return await scope.enter_async_context(session.open())
    async with AsyncExitStack() as stack:
        lead = None
        main_box = await stack.enter_async_context(tools(tree))
        async def supervisor():
            nonlocal lead
            if lead is None:
                lead = await open_session(stack,route("execution"),"orchestrate",main_box)
            return lead

        async def plan_step(_):
            result = await guarded((await supervisor()).ask({**context,"tiers":dict(enumerate(TIERS)),
                "skills":SKILLS,"task":"Inspect via terminal without edits. Set acceptance criteria and select technologies. Work alone "
                "(workers=[]) unless splitting is useful. Otherwise assign non-overlapping exact file paths, "
                "zero-based dependency indices, specialty, lowest sufficient tier index and complexity rationale. "
                "Explain complexity and risks in detail for tiers above 2. Reserve tiers 5-6 for complex multi-file or dependent high risk work. Max 8 workers."}, PLAN), guard)
            for job in result["workers"]:
                if job["tier"] == 6 and not escalation(job,feedback):
                    job["tier"] = 3
            validate_plan(result,feedback)
            return result

        plan = await once("plan",plan_step)
        order = validate_plan(plan,feedback)
        jobs = plan["workers"]

        async def loop(label, base, job, session_factory, initial, box):
            current, history = initial, []
            budget = 12 + min(36, len(initial)//4 + len(plan["criteria"])*2)
            for step in range(budget):
                async def propose(_):
                    if box.tree != current:
                        await box.reset(current)
                    if public and archive:
                        box.checkpoint = root+"/"+prefix
                        saved = archive.workspace(box.checkpoint)
                        if saved is not None:
                            from .project_runtime import validate
                            restored = validate(saved) if saved else {}
                            if label!="lead" and any(e["path"] not in job["paths"] for e in changes(current,restored)):
                                raise CodexError("Checkpoint outside assignment")
                            await box.reset(restored)
                    session = await session_factory()
                    recovered = {}
                    first_turn = step==0 or not getattr(session,"has_work_context",False)
                    if public and first_turn and archive:
                        recovered["saved_pages"] = sorted(box.archive.saved_urls())[:32]
                        if "result.json" in box.tree:
                            recovered["checkpoint"] = "Inspect and continue the saved result.json. Recheck evidence before counting rows."
                        if step == 0 and label == "lead":
                            prior = worker.store.query("""SELECT c.result FROM codex_runs c
                                JOIN dag_runs d ON d.id=c.task_run WHERE instr(d.workflow,?)=1
                                AND instr(d.workflow,'/native/lead/')>0
                                AND d.state='failed' AND c.state='done' AND c.result IS NOT NULL
                                ORDER BY c.rowid DESC LIMIT 1""",(key+"/universal-v2/",))
                            if prior:
                                previous = json.loads(prior[0]["result"])
                                recovered["previous_research"] = {k:previous[k][:1300] for k in ("summary","limitations")
                                                                   if isinstance(previous.get(k),str)}
                        recovered["saved_searches"] = [
                            {"query":query,"urls":[hit["url"] for hit in json.loads(value)[:5]]}
                            for query,value in [(k,v) for k,v in box.queries.items()
                                                if not k.startswith("links:")][-4:]]
                        recovered["resume"] = ("These are earlier tool results for this order. "
                                               "Read saved_pages first with page/find. Use cached URLs before new searches. "
                                               "Snippets are unverified and cannot prove a claim.")
                    # A continuing thread already has the brief and plan in its first turn.
                    payload = context if first_turn else {"public_search":public}
                    action = await guarded(session.ask({**payload,**recovered,"files":public_tree(box.tree),
                        "plan":plan if first_turn else {"criteria":plan["criteria"]},
                        "assignment":job,"previous":history[-2:],
                        "task":"MANDATORY: call the terminal tool now to inspect, create, edit and test files directly under /work. "
                        "The terminal is persistent. Only change assigned paths as a worker. "
                        "Use preview to inspect rendered web work and correct defects. "
                        "For public research choose native Web Search, browser, page or find. Check exact quotes with page. "
                        "Use the interactive browser for dynamic public pages; wait for results, then read archived documents with page. "
                        "Use recall and alternative sources when needed. If native search is absent, use search with a batch of queries. "
                        "Return finish=true and reproducible offline tests (argv and stdin) when ready."}, ACTION),guard)
                    session.has_work_context = True
                    if box.proc:
                        try:
                            action["edits"] = changes(current,await box.snapshot())
                        except GuestError:
                            if not public or action["commands"]:
                                raise
                            # A blocked research report must not promote an unchecked workspace.
                            raise CodexError("Research incomplete: no validated deliverable; workspace review required") from None
                    action.setdefault("edits",[])
                    if not action["edits"] and not current:
                        action["finish"] = False
                        action["commands"] = []
                    action["evidence"] = box.evidence
                    if label != "lead" and any(e["path"] not in job["paths"] for e in action["edits"]):
                        raise CodexError("Write outside assignment")
                    return action
                prefix = f"native/{label}/{step}/" + fingerprint_of([current,history])
                act = await once(prefix+"/proposal",propose)
                async def execute(_):
                    if not current and not act["edits"]:
                        return {"edits":[],"error":"Workspace is EMPTY. You must invoke terminal to create the assigned files. A summary does not edit files."}
                    try:
                        candidate, report = await perform(runtime,current,act,guard)
                        return {"edits":changes(current,candidate),"report":report}
                    except (GuestError, KeyError) as exc:
                        return {"edits":[],"error":str(exc)[:400]}
                result = await once(prefix+"/run",execute)
                if result["edits"]:
                    current = edit(current,result["edits"])
                history.append({k:v for k,v in result.items() if k!="edits"})
                box.evidence.update(act.get("evidence",{}))
                if (act["finish"] and act["commands"] and "report" in result
                        and all(c["exit"] == 0 for c in result["report"]["commands"])):
                    return {**{k:act[k] for k in PATCH["properties"]},"edits":changes(base,current),"evidence":dict(box.evidence)}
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
                    box = await local.enter_async_context(tools({}))
                    async def acquire():
                        nonlocal session
                        if session is None:
                            session = await open_session(local,TIERS[job["tier"]],job["justification"],box)
                        return session
                    inherited = [e for part in inputs.values() for e in part["edits"]]
                    base = edit(tree,inherited) if inherited else tree
                    return await loop(str(i),base,job,acquire,base,box)
            return Node(str(i),"Developer",work,tuple(map(str,sorted(ancestors[i]))),context=job)

        parts = await dag.execute(root+"/workers",[specialist(i) for i in order]) if jobs else {}
        merged = [e for i in order for e in parts[str(i)]["edits"]]
        for item in parts.values():
            main_box.evidence.update(item.get("evidence",{}))
        await main_box.reset(edit(tree,merged) if merged else tree)
        return await loop("lead",tree,{"integrate":True,"verified":main_box.evidence},supervisor,main_box.tree,main_box)
