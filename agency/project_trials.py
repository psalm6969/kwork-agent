"""Offline fixtures. Explicit --live uses the existing subscription in a separate trial DB."""
import asyncio
import json
from pathlib import Path
import sys
from .codex import Codex, CODEX_SLOTS, CodexLimitError
from .intelligent import IntelligentOrders
from .orders import OrderExecutor
from .project_runtime import pack, ProjectPython
from .store import Store

ROOT = Path(__file__).resolve().parents[1]
WEB = {
    "app.py": '''import json
from catalog import products
from views import page

def application(env, start_response):
    path = env["PATH_INFO"]
    if path == "/":
        body, mime, status = page(products()), "text/html", "200 OK"
    elif path == "/health":
        body, mime, status = '{"ok":true}', "application/json", "200 OK"
    else:
        body, mime, status = "Missing", "text/plain", "404 Not Found"
    data = body.encode()
    start_response(status, [("Content-Type",mime+"; charset=utf-8"), ("Content-Length",str(len(data)))])
    return [data]
''',
    "catalog.py": '''import json
def products():
    with open("products.json", encoding="utf8") as f:
        return json.load(f)
''',
    "views.py": '''from html import escape
def page(items):
    return "<h1>Catalog</h1><ul>" + "".join("<li>"+escape(p["name"])+"</li>" for p in items) + "</ul>"
''',
    "products.json": json.dumps([dict(id=i, name=n, price=p, stock=s) for i,n,p,s in [
        (1,"Desk lamp",45,3),(2,"Travel Mug",15,0),(3,"Oak Desk",120,2),(4,"Desk Mat",15,5),
        (5,"USB & Hub",32,4),(6,"Desk Tray",15,1),(7,"Cable",8,9),(8,"Lamp Mini",25,0),
        (9,"Pencil",3,80),(10,"Папка",8,2),(11,"Paper",12,8),(12,"Clip",1,120)]]),
    "request.py": '''import json,sys
from app import application
from urllib.parse import urlsplit
url=urlsplit(sys.argv[1])
response={}
def start(status,headers):
    response.update(status=int(status[:3]),mime=dict(headers)["Content-Type"].split(";")[0])
body=b"".join(application(dict(PATH_INFO=url.path,QUERY_STRING=url.query,REQUEST_METHOD="GET"),start)).decode()
response["body"]=json.loads(body) if response["mime"]=="application/json" else body
print(json.dumps(response))
'''}
BRIEF_WEB = """Extend the existing WSGI shop, preserve /, /health and 404. Implement GET /api/products in app.py
with filtering and paging logic in catalog.py. JSON response with keys total (count before paging) and ids (array of integer IDs).
q case-insensitive substring Unicode, stock=1 only in-stock (default 0 all), sort by ascending price then ID.
page default 1, size default 3, both positive decimal integers, size <= 20. Any invalid paging or stock
must give 400 JSON {"error":"invalid"}. Do not change request.py or data. Add unittest module and run it
and a smoke request via python request.py URL. No real sockets; test WSGI directly."""
def web_vectors():
    for path, status, body in [
        ("/health",200,{"ok":True}),("/api/products",200,{"total":12,"ids":[12,9,7]}),
        ("/api/products?q=DEsk&size=2&page=2",200,{"total":4,"ids":[1,3]}),
        ("/api/products?stock=1&q=lamp",200,{"total":1,"ids":[1]}),
        ("/api/products?q=%D0%9F%D0%90",200,{"total":1,"ids":[10]}),
        ("/api/products?q=%26",200,{"total":1,"ids":[5]}),
        ("/api/products?size=21",400,{"error":"invalid"}),
        ("/api/products?page=0",400,{"error":"invalid"}),("/api/products?stock=no",400,{"error":"invalid"})]:
        yield ["python","request.py",path],"",dict(status=status,mime="application/json",body=body)

LEDGER = {"main.py":'''import sys,json,csv
from reconcile import totals

if __name__ == "__main__":
    print(json.dumps(totals(csv.DictReader(sys.stdin))))
''',"reconcile.py":'''def totals(rows):
    sums = {}
    for row in rows:
        sku = row["sku"]
        sums[sku] = sums.get(sku,0) + int(float(row["amount"])*100)
    return dict(cents=sums)
''',"README.md":"From the warehouse export: python main.py < batch.csv. Integer cents expected."}
BRIEF_LEDGER = """Fix the existing reconciliation CLI. Keep main.py unchanged. CSV event_id,sku,kind,amount.
Strip whitespace, normalize SKU uppercase, case-sensitive nonempty event ID. First valid event wins;
later valid copies count as duplicates, malformed rows always count invalid and never reserve IDs.
Only sale and refund allowed. Positive amounts only, ASCII decimals with optional dot or comma
and one or two fractional digits; reject exponent notation, signs, missing fields, extra fields.
Use exact integer cents. Subtract refunds. Keep zero balances. Stream input.
Return JSON with keys cents (sku to integer map), duplicates and invalid (integer counts). Add and run unittest regressions
and smoke-test main.py with stdin. No third party dependencies."""
def ledger_vectors():
    header="event_id,sku,kind,amount\n"
    yield ["python","main.py"],header+'1, x ,sale,"0,29"\n1,X,sale,99\n2,x,refund,0.29\n',dict(cents={"X":0},duplicates=1,invalid=0)
    yield ["python","main.py"],header+"a,A,sale,1e3\na,A,sale,10.5\nb,B,sale,0\nc,C,refund,4.123\nd,D,sale,1,2\nx,X,sale\n",dict(cents={"A":1050},duplicates=0,invalid=5)
    yield ["python","main.py"],header+"",dict(cents={},duplicates=0,invalid=0)
    batch="".join(f"{i},sku{i%4},sale,0.29\n" for i in range(4000))
    yield ["python","main.py"],header+batch+batch,dict(cents={f"SKU{i}":29000 for i in range(4)},duplicates=4000,invalid=0)

CASES = {"web":(WEB,BRIEF_WEB,web_vectors),"ledger":(LEDGER,BRIEF_LEDGER,ledger_vectors)}

class TrialPython(ProjectPython):
    """Owner-approved formatting for exactly two synthetic model outputs."""
    protected = ("main.py", "request.py", "products.json")

    def prepare_edits(self, changes):
        import ast
        from hashlib import sha256
        from .privacy import has_credentials

        result = []
        for change in changes:
            text = change["text"]
            key = sha256(text.encode()).hexdigest()
            if change["path"] == "catalog.py" and key in {
                "45fc6240300212f5cd8bbb2a45f01007f0acedee3b559915670360a39b9bdf2b",
                "7d9c9c1435ca122ca40815c025bb16b4b9cfe8a84ea4bc378fc97d684ca806c0",
            }:
                original = ast.parse(text)
                slices = [node for node in ast.walk(original) if isinstance(node, ast.Slice)]
                if len(slices) != 1:
                    raise ValueError("Unexpected slice count")
                part = ast.get_source_segment(text, slices[0])
                if part not in ("start:start + page_size", "start:start + size") or text.count(part) != 1:
                    raise ValueError("Unexpected slice")
                updated = text.replace(part, "(start):" + part.split(":")[1])
                if ast.dump(original) != ast.dump(ast.parse(updated)) or has_credentials(updated):
                    raise ValueError("Trial equivalence or credential check failed")
                print("Equivalent AST; credential check passed", key, sha256(updated.encode()).hexdigest())
                change = dict(change, text=updated)
            result.append(change)
        return result


async def trial(live=False, primary_reserve=True):
    runtime = TrialPython(fuel=18_000_000_000)
    for label,(files,_,vectors) in CASES.items():
        pack(files)
        argv, stdin, _ = next(vectors())
        print(label,"baseline",runtime.run_command(files,argv,stdin),flush=True)
    if not live:
        return
    root = ROOT/"state"/"stage5-trials"
    store = Store(root/"sandbox.sqlite3", simulation=True)
    orders = OrderExecutor(root/"orders",store)
    model = Codex(ROOT/"skills",trial_primary_reserve=primary_reserve,timeout=240,slot_dir=CODEX_SLOTS,concurrency=1,
                  daily_limit=lambda:store.settings()["runtime_daily_ai"])
    worker = IntelligentOrders(orders,model,None,root/"library",project_runtime=runtime,
                                project_checks={k:list(v()) for k,(_,_,v) in CASES.items()})
    for label,(files,brief,_) in CASES.items():
        home=orders.workspace(label)
        if not home.exists():
            orders.create(label,brief,{"kind":"technical_project"})
            (home/"input/project.zip").write_bytes(pack(files))
        try:
            result=await worker.run(label)
        except CodexLimitError as exc:
            print("waiting_quota",str(exc))
            break
        print(label,result.status,result.message,flush=True)
        if result.status=="qa_passed":
            print(orders.verified_delivery(label).checksum,flush=True)
        elif result.status!="needs_review":
            break
    for row in store.query("SELECT model,effort,pid,thread_id,state,usage FROM codex_runs"):
        print(dict(row))

if __name__ == "__main__":
    args = sys.argv[1:]
    asyncio.run(trial(args in (["--live"], ["--live", "--use-primary"]), "--use-primary" not in args))
