import asyncio
from datetime import datetime,timedelta
import json

import pytest
from agency.sandbox import SandboxRun
from agency.sandbox_public import PublicCase,buyer_review
from agency.sandbox_cases import build_input,BY_ID
from agency.orders import OrderError


@pytest.mark.parametrize("revise",[False,True])
def test_pilot_resume_and_final(tmp_path,revise):
    file=tmp_path/"book.xlsx"
    build_input(BY_ID["05"],file,1)
    case=PublicCase("901","Excel","Excel","clean_excel","Убрать дубли",budget=800,days=4,
                    scope="Убрать дубли Excel",attachments={"book.xlsx":file.read_bytes()},
                    pilot="Показать предварительную книгу",pilot_hours=12)
    def reopen():
        run=SandboxRun(tmp_path,case,ai=True,model=object(),guest=object())
        run.market.buyer_review=buyer_review(tmp_path)
        run.market.clients={case.id:run.market}
        return run

    run=reopen()
    with run.store.connection(immediate=True) as db:
        db.execute("INSERT INTO sandbox_receipts VALUES(?,?,?)",("901",json.dumps(dict(price=800,days=3)),"interested"))
        run.market.exchange_message(db,"scope-confirmation",case.scope)
    assert run.negotiate(1)
    run.market.change("awarded")

    def advance(expected):
        asyncio.run(run.step())
        assert run.market.state()["stage"]==expected,run.status()

    def decide(revision, verdict, bad=False):
        path,=(tmp_path/"buyer").glob(f"*-{revision}-*.request.json")
        request=json.loads(path.read_bytes())
        receipt={k:request[k] for k in ("revision","order_id","sha256")}
        receipt["verdict"]=verdict
        if verdict=="revision_requested":
            receipt["changes"]="Повторно проверьте пустые строки и пробелы"
        if bad:
            receipt["sha256"]="0"*64
        path.with_name(path.name.replace(".request.",".receipt.")).write_text(json.dumps(receipt))

    advance("queued")
    advance("qa_passed")
    advance("buyer_wait")
    run=reopen()
    advance("buyer_wait")
    assert not run.store.query("SELECT * FROM finance")
    assert "12 ч." in run.market.terms[3]
    assert len(run.store.query("SELECT * FROM orders"))==1
    decide(0,"accepted")
    with pytest.raises(OrderError):
        asyncio.run(run.step())
    decide(0,"approved")
    run.store.update(halted=True)
    advance("buyer_wait")
    run.store.update(halted=False)
    advance("awarded")
    advance("queued")
    dates={r["id"]:datetime.fromisoformat(r["deadline"]) for r in run.store.query("SELECT * FROM orders")}
    assert dates["901"]-dates["901-pilot"]==timedelta(hours=60)
    advance("qa_passed")
    advance("buyer_wait")
    assert not run.store.query("SELECT * FROM finance")
    decide(1,"accepted",True)
    with pytest.raises(OrderError):
        asyncio.run(run.step())
    if revise:
        decide(1,"revision_requested")
        advance("revision_requested")
        assert not run.store.query("SELECT * FROM finance")
        run=reopen()
        async def confirm(context):
            assert "пустые строки" in context["history"][-1]["body"]
            return dict(ready=True,message="Исправлю в согласованных пределах.",blockers=[])
        run.agency.intelligent.routes.confirm_terms=confirm
        advance("queued")
        # Simulate an interruption after the new task commit, before the session update.
        run.market.change("revision_requested",revision=1)
        run=reopen()
        advance("queued")
        assert "пустые строки" in (run.orders.workspace("901-r2")/"task.md").read_text(encoding="utf8")
        run=reopen()
        advance("qa_passed")
        advance("buyer_wait")
        decide(2,"accepted")
    else:
        decide(1,"accepted")
    run=reopen()
    advance("accepted")
    run.market.change("buyer_wait")
    run=reopen()
    advance("accepted")
    assert len(run.store.query("SELECT * FROM qa_receipts"))==2+revise
    for row in run.store.query("SELECT * FROM sandbox_deliveries"):
        from agency.orders import digest
        assert row["digest"]==digest(tmp_path/"buyer"/row["name"])
    assert len(run.store.query("SELECT * FROM finance"))==2
    assert len(run.store.query("SELECT * FROM sandbox_deliveries"))==2+revise
    assert len(run.store.query("SELECT * FROM tasks WHERE kind='order'"))==2+revise
