import asyncio
from unittest.mock import AsyncMock
import pytest

from agency import project_qa as qa, project_effects as effects, universal
from agency.orders import OrderError
from agency.project_runtime import Run, GuestError
from agency.project_container import ContainerProject
from agency.table_delivery import reconcile_formula
from test_developer_remediation import scenario, proposal, blocked


def test_typed_constant():
    for text,value in [("Always return true",True),("Всегда выводить 18",18),
                       ("Always print Ready Now","Ready Now"),("При любом вводе выведите RED","RED")]:
        assert qa.invariant("Run python cli.py. "+text,[value]*3)
    assert not qa.invariant("Do not always print RED. Print BLUE when input is 8.",["RED"])
    assert not qa.invariant("Always return 1",[True])


def test_coverage():
    assert not qa.product_contract("БД не нужна. Google Apps Script не используем.",{},universal=True)["effects"]
    for spec in (dict(conflict=True),dict(missing=["data"]),dict(product="external"),
                 dict(deliverable="csv",required_files=["x.txt"]),dict(negotiation=dict(confirmed_scope="new"))):
        with pytest.raises(OrderError):
            qa.prerequisites("old",spec)
    files={"app.py":"print(1)","info.md":"TBD"}
    checks=[(["python","app.py"],"",1)]
    product=qa.product_contract("В комплект обязательно входит info.md",{},universal=True)
    with pytest.raises(OrderError,match="FILE"):
        effects.launch(product,files,checks,"app.py")
    files["info.md"]="Run in sandbox"
    with pytest.raises(OrderError,match="ENTRY"):
        effects.launch(product,files,checks,"other.py")
    files["README.md"]="python app.py\n- Для запуска используйте python missing.py"
    with pytest.raises(OrderError,match="README"):
        effects.launch(product,files,checks,"app.py")


def test_row_identity():
    raw={"in.csv":"item,units,price\nX,1,2\nY,2,4\n"}
    def verify(rows):
        reconcile_formula("amount = units * price",raw,{"sheet":[["item","amount"],*rows]})
    verify([["Y",8],["X",2]])
    for rows in [[["X",2],["X",2]],[["X",2],["Y",9]],[["X",2]]]:
        with pytest.raises(GuestError):
            verify(rows)


def test_retry_command_revoke(tmp_path,monkeypatch):
    w=scenario(tmp_path,"Run python main.py",{},[(["python","main.py"],"",2)])
    files={"main.py":"print(2)"}
    dev=AsyncMock(side_effect=[proposal(files,["python","bad.py"]),proposal(files)])
    monkeypatch.setattr(universal,"develop",dev)
    monkeypatch.setattr(ContainerProject,"run_command",lambda self,tree,cmd,data:Run(int(cmd[1] not in tree),"2",""))
    res=asyncio.run(w.run("case"))
    assert res.status=="qa_passed" and dev.await_count==2,res.message
    assert w.orders.prepare_delivery("case",approved=True).is_file()
    w.project_checks["case"]=[(["python","main.py"],"",3)]
    with pytest.raises(OrderError,match="policy"):
        w.orders.verified_delivery("case")
    with pytest.raises(OrderError,match="policy"):
        w.orders.prepare_delivery("case",approved=True)


def test_restore_ttl_and_loss(tmp_path):
    from agency.store import Store
    from agency.source_archive import SourceArchive
    db=Store(tmp_path/"dry.db",simulation=True)
    a=SourceArchive(db,"r")
    full={"one.py":"print(1)","two.py":"print(2)"}
    a.save_workspace("a",full)
    a.save_workspace("a",{"one.py":"print(3)"})
    assert a.workspace("a")==full
    db.write("UPDATE workspace_expiry SET expires=0")
    assert a.workspace("a") is None


def test_gap():
    from agency.app_session import Session
    s=Session(None,universal.TIERS[0],lambda:None,"test")
    s.thread,s.turn,s.usage="t","a",{}
    def event(n):
        s.account(dict(threadId="t",turnId=s.turn,tokenUsage=dict(total=dict(totalTokens=n) if n else {})))
    for n in (11,23,23):
        event(n)
    assert s.usage["totalTokens"]==23
    s.turn,s.baseline,s.usage="b",s.cumulative,{}
    for n in (30,None,33):
        event(n)
    assert s.usage=={"totalTokens":10,"incomplete":True}


def test_protocol_plan():
    import json
    brief="POST /items with item.sku then PUT /link with id from prior response using BACKEND_URL"
    protocol=dict(client=dict(endpoint="BACKEND_URL",steps=[
        dict(method="POST",path="/items",key="item.sku",value="input"),
        dict(method="PUT",path="/link",key="id",value="id")]))
    plan=dict(protocol_json=json.dumps(protocol),blockers=[])
    assert effects.compile_protocol(plan,brief)==protocol
    with pytest.raises(OrderError):
        effects.compile_protocol(plan,brief.replace("PUT","DELETE"))


def test_dynamic_client(tmp_path,monkeypatch):
    import json
    w=scenario(tmp_path,"Run python main.py. HTTP client POST /items with sku using SERVICE_URL, print response id.",{})
    plan=dict(protocol_json=json.dumps(dict(client=dict(endpoint="SERVICE_URL",
        steps=[dict(method="POST",path="/items",key="sku",value="input")]))),blockers=[])
    monkeypatch.setattr(w,"ask",AsyncMock(return_value=plan))
    monkeypatch.setattr(universal,"develop",AsyncMock(return_value=proposal(
        {"main.py":"print(1)","README.md":"python main.py"})))
    monkeypatch.setattr(ContainerProject,"run_command",lambda self,tree,cmd,data:Run(0,"1",""))
    probe=AsyncMock(return_value=None)
    monkeypatch.setattr(effects,"observe",probe)
    res=asyncio.run(w.run("case"))
    assert res.status=="qa_passed" and probe.await_count==6,res.message
    assert len({call.args[3] for call in probe.await_args_list})==2


def test_checked_candidate_recovery(tmp_path,monkeypatch):
    import subprocess,sys
    from agency.orders import OrderExecutor
    from agency.store import Store
    w=scenario(tmp_path,"Run python main.py",{},[(["python","main.py"],"",2)])
    monkeypatch.setattr(universal,"develop",AsyncMock(return_value=proposal({"main.py":"print(2)"})))
    monkeypatch.setattr(ContainerProject,"run_command",lambda *a:Run(0,"2",""))
    assert asyncio.run(w.run("case")).status=="qa_passed"
    good=w.orders.verified_delivery("case").data
    # Kill only the disposable writer while its update is still uncommitted.
    proc=subprocess.run([sys.executable,"-I","-c",
        "import sqlite3,os,sys; db=sqlite3.connect(sys.argv[1]); db.execute('DELETE FROM checked_versions'); os._exit(7)",
        str(w.store.path)],timeout=10)
    assert proc.returncode==7
    orders=OrderExecutor(tmp_path/"orders",Store(w.store.path,simulation=True))
    orders.project_checks=w.project_checks
    home=orders.workspace("case")
    (home/"qa/result.json").unlink()
    (home/"output/project.zip").write_bytes(b"bad")
    assert orders.checked_candidate("case").data==good
    with pytest.raises(OrderError):
        orders.prepare_delivery("case",approved=True)
    (home/"input/extra.txt").write_text("new")
    assert orders.checked_candidate("case") is None
    (home/"input/extra.txt").unlink()
    orders.store.write("UPDATE checked_versions SET artifact=?",(b"bad",))
    with pytest.raises(OrderError,match="Corrupt"):
        orders.checked_candidate("case")


@pytest.mark.skipif(__import__("os").getenv("AGENCY_TEST_ROOTLESS")!="1",reason="pinned WSL executor")
@pytest.mark.parametrize("mutation",["ok","reuse","late_error"])
def test_queued_observer(tmp_path,monkeypatch,mutation):
    from agency.engine import Agency
    import json
    brief=("Run python main.py. HTTP client using SERVICE_URL. POST /items with item.sku from stdin. "
           "PUT /links with id from previous response. Print the final id. Handle disconnect and timeout. "
           "No file changes on failure. README.")
    w=scenario(tmp_path,brief,{})
    w.store.update(mode="sandbox")
    agency=Agency(w.store,[],orders=w.orders,intelligent=w,stop_file=tmp_path/"stop.flag",external_writes=False)
    # Model fixture supplies a declarative answer. No trusted vectors or per-order server.
    plan=dict(client=dict(endpoint="SERVICE_URL",steps=[
        dict(method="POST",path="/items",key="item.sku",value="input"),
        dict(method="PUT",path="/links",key="id",value="id")]))
    monkeypatch.setattr(w,"ask",AsyncMock(return_value=dict(protocol_json=json.dumps(plan),blockers=[])))
    src="""import json,os,sys,urllib.request
def send(method,path,body):
    req=urllib.request.Request(os.environ['SERVICE_URL']+path,json.dumps(body).encode(),method=method)
    with urllib.request.urlopen(req,timeout=0.5) as f:
        return json.load(f)['id']
try:
    first=send('POST','/items',dict(item=dict(sku=sys.stdin.read())))
    last=send('PUT','/links',dict(id=first))
    print(last)
except OSError:
    sys.exit(2)
"""
    if mutation=="reuse":
        src=src.replace("print(last)","print(first)")
    if mutation=="late_error":
        src=src.replace("    sys.exit(2)","    if 'first' in globals(): open('bad.txt','w').write(first)\n    sys.exit(2)")
    dev=AsyncMock(return_value=proposal({"main.py":src,"README.md":"python main.py"},["python","-m","py_compile","main.py"]))
    monkeypatch.setattr(universal,"develop",dev)
    assert agency.enqueue_order("case")
    assert asyncio.run(agency.process_one({"order"},order_id="case"))
    status=w.store.query("select status from orders where id='case'")[0]["status"]
    if mutation=="ok":
        assert status=="qa_passed",w.store.query("select outcome from task_results")
        assert w.orders.prepare_delivery("case",approved=True).is_file()
    else:
        assert status=="needs_review"
        with pytest.raises(OrderError):
            w.orders.verified_delivery("case")
        reason=w.store.query("select outcome from task_results")[0]["outcome"]
        assert ("RESPONSE" if mutation=="reuse" else "ERROR") in reason,reason


def test_order_budget_restart(tmp_path):
    from agency.dag import RuntimeJournal,ORDER_SCOPE
    from agency.store import Store
    from agency.codex import CodexError
    db=Store(tmp_path/"cost.db",simulation=True)
    journal=RuntimeJournal(db)
    token=ORDER_SCOPE.set(("job","v1",{"calls":3,"tokens":20}))
    try:
        rid=journal.codex_context("fixture","low","",{})
        with pytest.raises(CodexError,match="unconfirmed"):
            journal.codex_context("fixture","low","",{})
        journal.codex_update(rid,state="done",usage='{"totalTokens":20}')
        with pytest.raises(CodexError,match="token budget"):
            RuntimeJournal(db).codex_context("fixture","low","",{})
        ORDER_SCOPE.set(("job","v2",{"calls":2}))
        journal.codex_context("fixture","low","",{})
        with pytest.raises(CodexError,match="QA reserve"):
            journal.codex_context("fixture","low","",{})
    finally:
        ORDER_SCOPE.reset(token)
    assert len(db.query("select * from order_spend"))==2


def test_no_artificial_reserve(tmp_path):
    from agency.codex import Codex,require_subscription,CodexLimitError
    m=Codex(".")
    m.slot_dir=tmp_path
    async def check():
        quota=dict(subscription_only=True,limit_reached=False,quota={"primary":{"used_percent":99}})
        async with m.host_slot():
            require_subscription(quota,reserve=4)
            async with m.host_slot():
                require_subscription(quota,reserve=4)
            quota["quota"]["primary"]["used_percent"]=100
            with pytest.raises(CodexLimitError):
                require_subscription(quota)
    asyncio.run(check())


def measure_batch(root, n):
    from agency.engine import Agency
    from agency.orders import OrderExecutor
    from agency.store import Store
    from time import perf_counter
    from math import ceil
    from threading import Lock, Barrier
    store=Store(root/"load.db",simulation=True)
    store.update(cold_start=False,max_active_orders=5)
    orders=OrderExecutor(root/"jobs",store)
    agency=Agency(store,[],orders=orders,stop_file=root/"STOP",external_writes=False)
    limit=store.active_limit(store.settings())
    group=Barrier(min(n,limit),timeout=10)
    lock=Lock()
    peak=active=0
    seen=[]
    original=orders.run
    def measured(oid):
        nonlocal peak,active
        with lock:
            active+=1
            peak=max(peak,active)
            seen.append(oid)
            wave=len(seen)
        try:
            if wave<=limit:
                group.wait()
            return original(oid)
        finally:
            with lock:
                active-=1
                times.append((perf_counter()-start)*1000)
    orders.run=measured
    before=store.path.stat().st_size
    times=[]
    for i in range(n):
        oid=f"job{i}"
        if i==limit:
            with pytest.raises(OrderError,match="предел"):
                orders.create(oid,"CSV",{"kind":"sales_summary","source":"input.csv"})
            # Simulate a backlog admitted before the operator reduced concurrency.
            store.update(max_active_orders=n)
        home=orders.create(oid,"CSV",{"kind":"sales_summary","source":"input.csv"})
        (home/"input/input.csv").write_text(f"category,amount\n{oid},12\n",encoding="utf8")
        assert agency.enqueue_order(oid) and agency.enqueue_order(oid)
    store.update(max_active_orders=limit)
    start=perf_counter()
    asyncio.run(agency.process_batch())
    assert not active and peak==min(limit,n) and len(seen)==len(set(seen))==n
    assert store.query("SELECT state,attempts FROM tasks")==[dict(state="done",attempts=1)]*n
    for oid in seen:
        assert oid in orders.verified_delivery(oid).read_text(encoding="utf-8-sig")
    assert not list(root.rglob("*.tmp"))
    return dict(n=n,limit=limit,peak=peak,p50_ms=round(sorted(times)[ceil(n*.5)-1],1),
                p95_ms=round(sorted(times)[ceil(n*.95)-1],1),db_delta=store.path.stat().st_size-before,
                bytes=sum(p.stat().st_size for p in root.rglob("*") if p.is_file()),retries=0,tmp=0)


def test_limit_plus_one(tmp_path):
    assert measure_batch(tmp_path,6)["peak"]==5


def test_migrate_and_recover_on_copy(tmp_path):
    import sqlite3
    from agency.store import Store
    from agency.dag import RuntimeJournal
    from agency.approvals import Actions
    db=Store(tmp_path/"old.db",simulation=True)
    db.enqueue("order","one",{"order_id":"job"},10)
    assert db.take()
    actions=Actions(db)
    key=actions.request("kwork","delivery","34",{"order_id":"job"})
    assert actions.decide(key,True,1)
    actions.begin(key,lambda:True,{"receipts":[]})
    backup=db.backup()
    RuntimeJournal(db)
    assert db.query("select * from order_spend")==[]
    db.restore_copy(backup,tmp_path/"rollback.db")
    for path in (db.path,tmp_path/"rollback.db"):
        copy=Store(path,simulation=True)
        copy.recover()
        assert copy.take()["task_key"]=="one"
        assert Actions(copy).get(key)["state"]=="unknown"
        with pytest.raises(PermissionError):
            Actions(copy).begin(key,lambda:True)
    broken=tmp_path/"broken"
    broken.write_bytes(b"broken SQLite"*100)
    with pytest.raises(sqlite3.DatabaseError):
        Store.restore_copy(broken,tmp_path/"target")
    assert not (tmp_path/"target").exists()


def test_owner_panel_redacts_and_revokes(tmp_path):
    from agency.telegram import Telegram
    from agency.engine import Agency
    from agency.store import Store
    from agency.orders import OrderExecutor
    from agency.approvals import Actions
    p=object.__new__(Telegram)
    p.store=Store(tmp_path/"panel",simulation=True)
    p.orders=OrderExecutor(tmp_path/"work",p.store)
    p.agency=Agency(p.store,[],orders=p.orders,external_writes=False)
    home=p.orders.create("test","private-title",{"kind":"sales_summary","source":"input.csv"})
    (home/"input/input.csv").write_text("category,amount\nprivate,12\n",encoding="utf8")
    assert p.agency.enqueue_order("test")
    asyncio.run(p.agency.process_batch())
    digest=p.orders.verified_delivery("test").checksum
    assert digest[:12] in p.panel("orders")
    (home/"task.md").write_text("private-change")
    actions=Actions(p.store)
    key=actions.request("kwork","delivery","1",{"order_id":"test"})
    actions.decide(key,True,1)
    actions.begin(key,lambda:True)
    p.store.recover()
    view=p.panel("orders")
    assert "private" not in view and "QA не подтверждено" in view and "сверить историю" in view


def test_export_codes_and_raster():
    import base64
    from agency.project_runtime import file_bytes,ExportError
    from agency.toolbox import Toolbox
    from types import SimpleNamespace
    for code in (40,41,42,43):
        box=SimpleNamespace(proc=True,execute=AsyncMock(return_value=(code,"a"*16)))
        with pytest.raises(GuestError if code==40 else ExportError,match="rule=") as issue:
            asyncio.run(Toolbox.snapshot(box))
        assert (type(issue.value) is GuestError)==(code==40)
    png="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    assert file_bytes("test.png",png)
    for name,data in (("test.png",png[:-8]),("test.jpg","/9j/"),("test.png","bad")):
        with pytest.raises(ExportError,match="raster"):
            file_bytes(name,data)


def test_inbound_change_without_platform_revision(tmp_path):
    from test_remediation_v3 import OrderSource,open_order,import_order,REF,SOURCE
    from agency.platform import MarketplaceMessage,PlatformError
    from dataclasses import replace
    async def check():
        source=OrderSource()
        db,orders,bridge=open_order(tmp_path,source)
        oid=await import_order(bridge)
        (orders.workspace(oid)/"input"/SOURCE.name).write_text("category,amount\nA,5\n")
        assert orders.run(oid).status=="qa_passed"
        key=await bridge.stage_fresh_delivery("kwork",REF.key)
        assert bridge.actions.decide(key,True,1)
        db.update(mode="semi_auto",mvp_verified=True)
        details=await source.read_order(REF)
        source.read_order=AsyncMock(return_value=replace(details,messages=(
            MarketplaceMessage("new","Change currency","inbound"),)))
        with pytest.raises((PermissionError,PlatformError,OrderError)):
            await bridge.execute_approved(key)
        assert source.uploads==0 and bridge.actions.get(key)["state"]=="stale"
        with pytest.raises(OrderError):
            orders.verified_delivery(oid)
    asyncio.run(check())


def test_unchanged_table_and_duplicate():
    source={"s.csv":"code,count\n01,3\n02,2\n"}
    rows=[["code","count"],["01",3],["02",2]]
    reconcile_formula("Convert CSV",source,{"sheet":rows})
    for changed in (rows[:-1],rows+[rows[1]], [rows[0],[1,3],rows[2]]):
        with pytest.raises(GuestError):
            reconcile_formula("Convert CSV",source,{"sheet":changed})


def test_scope_binding_and_dependencies():
    spec=dict(kind="technical_project",revision=1,negotiation=dict(revision=1,confirmed_scope="CLI"))
    with pytest.raises(OrderError,match="confirmation"):
        qa.prerequisites("CLI",spec)
    spec["negotiation"]["confirmation"]={"id":1}
    qa.prerequisites("CLI",spec)
    for path,data in [("requirements.txt","external"),("package.json",'{"dependencies":{"x":"latest"}}')]:
        with pytest.raises(OrderError,match="DEPENDENCY"):
            effects.launch({"required":[],"level":"functional","instructions":False},
                           {"main.py":"pass",path:data},[(["python","main.py"],"",None)],"main.py")


def test_cli_reports_all_turns_and_unknown():
    from agency.codex import record_turn
    total={}
    for n in [10,5]:
        record_turn(total,{"input_tokens":n,"output_tokens":1})
    assert total==dict(input_tokens=15,output_tokens=2)
    record_turn(total,None)
    assert total["incomplete"] and total["input_tokens"]==15


@pytest.mark.parametrize("fault",["race","stop","permission","mode","input","receipt","timeout","old"])
def test_offline_delivery_boundary(tmp_path,monkeypatch,fault):
    from test_remediation_v3 import OrderSource,open_order,import_order,REF,SOURCE
    from agency.platform import MarketplaceTransfer,Submission,PlatformError
    from agency.orders import digest

    class Local(OrderSource):
        delivery_revision_atomic=supports_delivery_snapshot=True
        async def deliver_order_file(self,ref,artifact,before,*,expected_revision,expected_sha256):
            assert digest(artifact)==expected_sha256 and expected_revision
            if fault=="stop":
                (tmp_path/"stop.flag").touch()
            if fault=="mode":
                self.store.update(mode="semi_auto")
            if fault=="permission":
                self.delivery_revision_atomic=False
            if fault=="input":
                (artifact.parent.parent/"input"/SOURCE.name).write_text("changed")
            before({"receipts":["old"]})
            self.uploads+=1
            receipt=MarketplaceTransfer("old" if fault=="old" else "new",artifact.name,expected_sha256,"submitted")
            self.transfers=(receipt,)
            if fault=="timeout":
                raise TimeoutError("lost response")
            return Submission("confirmed","fixture",transfer=receipt)

    async def check():
        source=Local()
        db,orders,bridge=open_order(tmp_path,source)
        source.store=db
        oid=await import_order(bridge)
        db.update(mode="full_auto",mvp_verified=True)
        download=bridge.stage_download("kwork",REF.key,SOURCE.key)
        assert bridge.actions.authorize_full_auto(download)
        with pytest.raises(PlatformError):
            await bridge.execute_approved(download)
        assert await bridge.reconcile_action(download)
        assert bridge.agency.enqueue_order(oid)
        assert await bridge.agency.process_one({"order"})
        key=await bridge.stage_fresh_delivery("kwork",REF.key)
        assert bridge.actions.authorize_full_auto(key)
        if fault=="receipt":
            def fail(*args):
                raise OSError("interrupted before commit")
            monkeypatch.setattr(bridge.actions,"finish",fail)
        outcomes=await asyncio.gather(*(bridge.execute_approved(key) for _ in range(2 if fault=="race" else 1)),
                                      return_exceptions=True)
        if fault in ("stop","permission","mode","input"):
            assert source.uploads==0 and isinstance(outcomes[0],(OrderError,PlatformError,PermissionError)),outcomes
            return
        assert source.uploads==1,outcomes
        db,orders,bridge=open_order(tmp_path,source)
        db.recover()
        if fault!="race":
            assert bridge.actions.get(key)["state"]=="unknown"
            with pytest.raises(PermissionError):
                await bridge.execute_approved(key)
            assert bool(await bridge.reconcile_action(key))==(fault!="old")
        assert bridge.actions.get(key)["state"]==("unknown" if fault=="old" else "confirmed")
        assert source.uploads==1
    asyncio.run(check())
