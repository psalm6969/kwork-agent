"""Offline trial with a fake buyer, adapter and Codex. No real browser or model."""
import asyncio
from datetime import datetime, timezone, timedelta
import json
import time

import pytest

from agency.codex import CodexResult
from agency.engine import Agency
from agency.intelligent import IntelligentOrders
from agency.kwork import Kwork
from agency.orders import OrderExecutor, digest
from agency.platform import (MarketplaceAttachment, MarketplaceDetails, MarketplaceMessage,
                             MarketplaceTransfer, PlatformError, Project, Proposal, Submission)
from agency.project_qa import PLAN
from agency.project_runtime import pack
from agency.step_trial import Trial, TrialStore, preflight
from agency.wasm import PythonGuest

BRIEF="Fix Python CLI main.py. Square argv[1]. Return JSON with keys square."
DEADLINE=(datetime.now(timezone.utc)+timedelta(days=3)).isoformat()


class Model:
    _quota_cache=(0,dict(subscription_only=True,quota=dict(primary=dict(used_percent=3,resets_at=time.time()+500))))

    def __init__(self):
        self.seen=[]

    async def analyze(self, payload):
        assert [p["project_id"] for p in payload]==["kwork/42"]
        draft=dict(title="Исправление Python CLI",body="Исправлю вычисление и проверю результат программы на примерах.",
                   price=500,days=1)
        data=dict(projects=[dict(project_id="kwork/42",score=98,draft=draft,
            estimate=dict(hours_low=1,hours_high=2,calls_low=2,calls_high=5))])
        return CodexResult(data,"offline","low",0,{})

    async def run(self, task, prompt, schema):
        if "confirmed_terms" in schema["properties"]:
            answer=dict(requirements_changed=True,confirmed_terms=["Cube instead of square"],
                        questions=["Уточните степень"] if "Maybe" in prompt else [],proposed_changes=[],draft_answer="")
        elif "blockers" in schema["properties"]:
            answer=dict(ready=True,blockers=[],message="")
        elif schema==PLAN:
            self.seen.append(("QA","Cube instead" in prompt))
            answer=dict(uncertainties=[],cases=[
                dict(criterion="cube",entry="main.py",arguments=[str(n)],stdin="",
                     expected_json=json.dumps({"square":n**3})) for n in (0,-3,8)])
        else:
            self.seen.append(("Developer","Cube instead" in prompt))
            answer=dict(summary="cube",limitations="",commands=[dict(argv=["python","main.py","4"],stdin="")],
                        edits=[dict(path="main.py",delete=False,
                              text="import sys,json\nprint(json.dumps(dict(square=int(sys.argv[1])**3)))")])
        return CodexResult(answer,"offline","low",0,{})


class Adapter:
    name="kwork"
    requires_release=supports_transfer_evidence=supports_delivery_snapshot=True
    project="42"
    state="active"
    offer_state="sent"
    found=False

    def __init__(self):
        self.sent=[]
        self.messages=[MarketplaceMessage("a","Cube instead of square","inbound")]
        self.card=Project("kwork","42","https://kwork.ru/projects/42/view","Доработать скрипт Python",BRIEF,500,500)

    async def scan(self):
        return [self.card]

    async def detail(self,pid):
        assert pid=="42"
        return self.card

    async def submit(self,offer,before):
        before()
        self.sent.append(offer.project_id)
        return Submission(self.offer_state,"fixture")

    async def reconcile(self,pid):
        assert pid=="42"
        return self.found

    async def read_conversation(self,ref):
        assert ref.key=="77"
        return MarketplaceDetails(ref,"",tuple(self.messages),source_project=self.project)

    async def send_order_message(self,ref,text,before):
        before([m.key for m in self.messages])
        self.messages.append(MarketplaceMessage("out",text,"outbound"))
        return Submission("confirmed","fixture")

    async def read_order(self,ref):
        assert ref.key=="79"
        return MarketplaceDetails(ref,BRIEF,attachments=(MarketplaceAttachment("src","client.zip"),),
            observed_state=self.state,expected_kopecks=50000,source_project=self.project,
            expected_commission_kopecks=10000,expected_net_kopecks=40000,
            finance=(("in","income",50000),("fee","commission",10000)) if self.state=="closed" else ())

    async def download_order_attachment(self,ref,item,path,before,*,expected_revision,record_saved):
        before()
        path.write_bytes(pack({"main.py":"print(0)"}))
        record_saved(digest(path))
        return Submission("confirmed","fixture")

    async def deliver_order_file(self,ref,path,before,*,expected_revision,expected_sha256):
        assert expected_revision and digest(path)==expected_sha256
        before({"receipts":[]})
        self.state="submitted"
        return Submission("confirmed","fixture",transfer=MarketplaceTransfer("t",path.name,expected_sha256,"submitted"))


def setup_trial(tmp_path):
    store=TrialStore(tmp_path/"agency.sqlite3")
    store.update(mode="semi_auto",mvp_verified=True)
    store.fee=20
    store.confirm_kwork_connects(2,"2099-01-01",source="fixture")
    orders=OrderExecutor(tmp_path/"orders",store)
    model=Model()
    adapter=Adapter()
    worker=IntelligentOrders(orders,model,None,tmp_path/"library",semi_auto=True,guest=PythonGuest())
    a=Agency(store,[adapter],model,tmp_path/"stop.flag",orders,worker)
    a.can_release=lambda *args:True
    t=Trial(a,"42")
    t.start(20)
    return t


def advance(t,until,limit=30):
    for _ in range(limit):
        status=t.status()
        if status["phase"]==until:
            return
        kwargs={"inbox":dict(address="/inbox/77"),"order":dict(address="/track?id=79"),
                "confirm":dict(deadline=DEADLINE)}.get(status["phase"],{})
        before=len(t.db.query("SELECT 1 FROM dag_runs"))
        asyncio.run(t.step(status["ticket"],confirm=status.get("confirm"),owner=1,**kwargs))
        assert len(t.db.query("SELECT 1 FROM dag_runs"))-before<=1
        t=Trial(t.a,t.pid)
    pytest.fail(str(t.status()))


def test_trial_resume_and_isolation(tmp_path):
    t=setup_trial(tmp_path)
    t.db.upsert(Project("kwork","43","other","Foreign","Excel",500,500),viewed=True)
    t.db.write("UPDATE projects SET status='analyzed' WHERE id='43'")
    t.db.offer("kwork",Proposal("43","Foreign","foreign",500,1),"foreign")
    assert t.db.decide_offer("kwork","43",True,t.a.stopped)
    ticket=t.status()["ticket"]
    advance(t,"analyst")
    with pytest.raises(RuntimeError,match="неактуален"):
        asyncio.run(t.step(ticket))
    advance(t,"offer")
    with pytest.raises(RuntimeError,match="Подтвердите"):
        asyncio.run(t.step(t.status()["ticket"]))
    advance(t,"buyer")
    assert t.api.sent==["42"]
    assert t.db.query("SELECT status FROM offers WHERE project_id='43'")[0]["status"]=="approved"
    assert t.a.codex.seen==[("QA",True),("Developer",True)]
    t.api.state="closed"
    advance(t,"done")
    rows=t.db.query("SELECT * FROM step_log WHERE stage='work'")
    assert rows[-1]["node"]=="QA/acceptance"
    assert all(r["result"]=="ok" and r["calls"]==0 and r["seconds"]>=0 for r in rows)


def test_trial_reconcile_and_revoke(tmp_path):
    t=setup_trial(tmp_path)
    t.api.offer_state="unknown"
    advance(t,"offer")
    for _ in range(2):
        st=t.status()
        assert asyncio.run(t.step(st["ticket"],confirm=st["confirm"]))["phase"]=="offer"
    t.api.found=True
    advance(t,"inbox")
    assert t.api.sent==["42"]
    t.api.project="43"
    with pytest.raises(PlatformError,match="связь"):
        advance(t,"negotiate")
    assert not t.db.query("SELECT 1 FROM market_records")
    t.api.project="42"
    advance(t,"work")
    st=t.status()
    t.api.messages.append(MarketplaceMessage("b","Actually different","inbound"))
    assert asyncio.run(t.step(st["ticket"]))["phase"]=="inbox"
    assert not t.a.codex.seen
    advance(t,"work")
    assert "Actually different" in t.status()["approved_scope"]
    assert st["local"]!=t.status()["local"]
    assert t.db.query("SELECT status FROM orders WHERE id=?",(st["local"],))[0]["status"]=="superseded"


def test_trial_stop_and_wallet(tmp_path):
    assert not preflight(tmp_path)["wallet"] and not list(tmp_path.iterdir())
    t=setup_trial(tmp_path)
    t.a.stop_file.touch()
    with pytest.raises(RuntimeError,match="STOP"):
        advance(t,"analyst")
    class Widget:
        def locator(self,*args): return self
        def filter(self,**kw): return self
        def all(self): return [self]
        def get_attribute(self,key): return None
        def inner_text(self): return "Коннекты\n25 из 30"
    assert Kwork._read_connects(Widget())[0]==25
    class Invalid(Widget):
        def inner_text(self): return "Коннекты\n31 из 30"
    assert Kwork._read_connects(Invalid())[0] is None


def test_manual_and_clarification(tmp_path):
    from agency.main import check_trial
    t=setup_trial(tmp_path)
    with pytest.raises(RuntimeError,match="пошаговое"):
        check_trial(t.db)
    advance(t,"offer")
    t.db.update(mvp_verified=False)
    st=t.status()
    with pytest.raises(RuntimeError,match="допуска"):
        asyncio.run(t.step(st["ticket"],confirm=st["confirm"]))
    t.api.found=True
    st=t.status()
    result=asyncio.run(t.step(st["ticket"],confirm=st["confirm"],history=True))
    assert result["phase"]=="inbox" and not t.api.sent
    assert t.db.kwork_connects()["needs_check"]
    t.db.update(mvp_verified=True)
    t.api.messages=[MarketplaceMessage("z","Maybe","inbound")]
    advance(t,"message")
    advance(t,"inbox")
    assert len(t.api.messages)==2
    assert asyncio.run(t.step(t.status()["ticket"]))["phase"]=="inbox"
    asyncio.run(t.step(t.status()["ticket"],cancel=True))
    assert t.status()["phase"]=="cancelled" and t.db.settings()["mode"]=="dry_run"
    check_trial(t.db)


def test_cancel_draft(tmp_path):
    t=setup_trial(tmp_path)
    advance(t,"offer")
    asyncio.run(t.step(t.status()["ticket"],cancel=True))
    assert t.offer()["status"]=="declined" and not t.api.sent


def test_monitor_cli_reopens_database(tmp_path,monkeypatch):
    from agency import main
    from agency.step_trial import run
    from types import SimpleNamespace
    t=setup_trial(tmp_path)
    advance(t,"inbox")
    monkeypatch.setattr(main,"STATE",tmp_path)
    monkeypatch.setattr(main,"ROOT",tmp_path)
    monkeypatch.setattr(main,"STOP",tmp_path/"stop.flag")
    monkeypatch.setattr(main,"Kwork",lambda **options:t.api)
    args=SimpleNamespace(command="watch",project="42",acceptance=False,live=True,
                         ticket=t.status()["ticket"],address="/inbox/77",polls=2)
    result=asyncio.run(run(args))
    assert result["phase"]=="negotiate" and result["ticket"]!=args.ticket
    assert t.api.sent==["42"]
    assert TrialStore(t.db.path).settings()["confirmed_fee_pct"] is None

def test_trial_acceptance_without_global_release(tmp_path, monkeypatch):
    """Exercise the CLI with an already used legacy slot and only a synthetic transport."""
    from agency import main
    from agency.step_trial import run
    from types import SimpleNamespace

    t = setup_trial(tmp_path)
    advance(t,"offer")
    t.db.update(mvp_verified=False)
    t.db.write("INSERT INTO live_offer_slot VALUES(1,'99','previous')")
    for name, value in (("ROOT",tmp_path),("STATE",tmp_path),("STOP",t.a.stop_file)):
        monkeypatch.setattr(main,name,value)
    monkeypatch.setattr(main,"read_config",lambda: {})
    monkeypatch.setattr(main,"Codex",lambda *a, **kw: Model())
    def adapter(**kw):
        permit = kw["permit"]
        assert permit("submit") and not permit("send_order_message") and not permit("deliver_order_file")
        return t.api
    monkeypatch.setattr(main,"Kwork",adapter)

    st = t.status()
    args = SimpleNamespace(command="next",project="42",ticket=st["ticket"],acceptance=True,live=True,
                           history=False,confirm="wrong",deadline=None,address=None)
    with pytest.raises(RuntimeError,match="Подтвердите"):
        asyncio.run(run(args))
    assert not t.api.sent
    args.confirm = st["confirm"]
    assert asyncio.run(run(args))["phase"]=="inbox"
    assert t.api.sent==["42"]
    assert t.db.query("SELECT project_id FROM live_offer_slot")==[{"project_id":"99"}]
    assert not t.db.settings()["mvp_verified"]
    assert t.db.query("SELECT project_id,state FROM kwork_wallet_uses")==[{"project_id":"42","state":"spent"}]
    with pytest.raises(RuntimeError,match="Нет действия"):
        asyncio.run(run(args))
    assert t.api.sent==["42"]


@pytest.mark.parametrize("change",["body","ticket","stop","paused","empty"])
def test_acceptance_rechecks_at_click(tmp_path, change):
    t = setup_trial(tmp_path)
    advance(t,"offer")
    t.db.update(mvp_verified=False)
    t.a.can_release=lambda *args:False
    st=t.status()
    assert not asyncio.run(t.a.send_one(project_id="42",trial_ticket=st["ticket"]))
    submit=t.api.submit
    async def race(proposal,before):
        if change=="body":
            t.db.write("UPDATE offers SET body='changed' WHERE project_id='42'")
        elif change=="ticket":
            t.db.write("UPDATE step_trials SET ticket='different' WHERE project='42'")
        elif change=="stop":
            t.a.stop_file.touch()
        elif change=="paused":
            t.db.control("role","Sales",True)
        else:
            t.db.write("UPDATE kwork_wallet SET remaining=0")
        return await submit(proposal,before)
    t.api.submit=race
    result=asyncio.run(t.step(st["ticket"],confirm=st["confirm"],acceptance=True))
    assert result["phase"]=="offer" and not t.api.sent
    assert not t.db.query("SELECT 1 FROM offer_attempts")
    assert not t.db.query("SELECT 1 FROM kwork_wallet_uses")
