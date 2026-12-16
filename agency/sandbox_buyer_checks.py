"""Buyer-only checks. This module and its data are never attached to a project."""
from collections import defaultdict
from io import BytesIO
import json
from xml.etree.ElementTree import iterparse
from zipfile import ZipFile, ZIP_STORED
from openpyxl import load_workbook
from .sandbox_commercial import rows, materials, project
from .project_runtime import unpack
from .project_flow import check_result


def expected(key, revision):
    if key == "29":
        latest = {}
        for wh, sku, rev, units, price in list(rows(key))[1:]:
            identity = wh, sku.strip().upper()
            latest[identity] = max(latest.get(identity, ()), (rev, units, price))
        totals = defaultdict(lambda: [0,0,0])
        debt = []
        for (wh,sku), (_,n,cost) in latest.items():
            totals[wh][0] += 1
            totals[wh][1] += n
            totals[wh][2] += n*cost
            if n < 0:
                debt.append((wh,sku,n))
        result = {"Summary":[("warehouse","items","units","value_kop"), *((wh,*v) for wh,v in totals.items())],
                  "Stock":[("warehouse","sku","revision","units","price_kop"),
                           *((*identity,*v) for identity,v in latest.items())]}
        if revision == 2:
            result["Debt"] = [("warehouse","sku","units"), *debt]
        return result
    if key == "30":
        seen = set()
        monthly = defaultdict(lambda: [0,0,0])
        counts = defaultdict(lambda: [0,0,0])
        for event,date,channel,status,amount in list(rows(key))[1:]:
            if event in seen or status == "void":
                continue
            seen.add(event)
            refund = int(status == "refund")
            group = monthly[date[:7],channel]
            group[refund] += amount
            group[2] += amount * (-1 if refund else 1)
            counts[channel][refund] += 1
            counts[channel][2] += amount * (-1 if refund else 1)
        result = {"Sales":[("month","channel","sales_kop","refunds_kop","net_kop"),
                           *((*k,*v) for k,v in monthly.items())]}
        if revision == 2:
            result["Channels"] = [("channel","paid_count","refund_count","net_kop"),
                                  *((k,*v) for k,v in counts.items())]
        return result
    data = json.loads(materials(key)["directory.json"])
    values = {}
    for page in data["pages"]:
        for org in page["results"]:
            d = org["details"]
            if d["govuk_status"] == "live":
                row = (d["slug"],org["title"],org["web_url"],page["source"])
                values[d["slug"]] = row if revision == 1 else (*row,d["abbreviation"] or "-")
    head = ("slug","title","web_url","source")
    return {"Directory":[head if revision == 1 else (*head,"abbreviation"), *values.values()],
            "License":[("attribution",),(data["license"],)]}


def workbook_ok(key, revision, data):
    wb = load_workbook(BytesIO(data),read_only=True,data_only=False)
    try:
        if key == "29":
            with ZipFile(BytesIO(data)) as archive:
                if any(entry.compress_type != ZIP_STORED for entry in archive.infolist()):
                    return False
                for page in wb.worksheets:
                    # Inspect the actual worksheet XML, not openpyxl's decoded string type.
                    with archive.open(page._worksheet_path) as source:
                        for _, node in iterparse(source):
                            if node.tag.rsplit("}",1)[-1] == "c":
                                if node.get("t") in ("s", "str", "e"):
                                    return False
                                node.clear()
        for sheet, target in expected(key,revision).items():
            if sheet not in wb.sheetnames:
                return False
            values = list(wb[sheet].values)
            if (not values or values[0] != target[0] or len(values) != len(target)
                    or any(type(v) is bool for row in values for v in row)
                    or set(values[1:]) != set(target[1:])):
                return False
        return True
    finally:
        wb.close()


def vectors(key, revision, buyer=False):
    if key == "32":
        items = json.loads(project(key)["inventory.json"])
        for days, budget in ((3, 901 if buyer else 600), (0, 50), (31, 1), (1, 9999), (30, 1500)):
            group = ("audio" if buyer else "light") if revision == 2 and days == 3 else None
            url = f"/available?days={days}&budget={budget}" + (f"&group={group}" if group else "")
            ok = 1 <= days <= 30
            pairs = sorted([[p["id"],days*p["daily"]] for p in items if ok and p["stock"] and
                            days*p["daily"] <= budget and (not group or p["group"] == group)],key=lambda p:(p[1],p[0]))
            yield ["python","request.py",url],"",dict(status=200 if ok else 400,unsafe=False,pairs=pairs)
        if revision == 2:
            yield ["python","request.py","/available?days=1&budget=999&group=missing"],"",dict(status=200,unsafe=False,pairs=[])
        for url,code in [("/",200),("/absent",404),("/available",400)]:
            yield ["python","request.py",url],"",dict(status=code,unsafe=False,pairs=[])
    elif key == "33":
        rate = 59 if buyer else 17
        row = dict(id="R", start="2026-02-01T12:00:00+02:00",end="2026-02-01T10:01:01Z",rate=rate)
        if revision == 2:
            row["cap_kop"] = rate+1
        total = min(rate*2,row.get("cap_kop",rate*2))
        for batch,amount,valid in [
            ([],0,0),([row,row],total,1),([dict(row,end="bad"),row],total,1),
            ([dict(row,end=row["start"]),dict(row,rate=0)],0,0),
            ([dict(row,id="")],0,0),
            ([dict(row,end="2026-02-02T10:00:00Z")],min(rate*1440,row.get("cap_kop",rate*1440)),1)]:
            yield ["python","main.py"],json.dumps(batch),dict(total_kop=amount,accepted=valid,rejected=len(batch)-valid)
    else:
        sku = "ZX" if buyer else "XX"
        row = dict(sku=sku,qty=8)
        other = dict(sku="D",qty=2)
        if revision == 2:
            row.update(reserved=3)
            other.update(reserved=9)
        for pages in [[[]],[[row]],[[dict(row,qty=12)],[],[other,row]]]:
            stock = {r["sku"]:max(0,r["qty"]-r.get("reserved",0)) for page in pages for r in page}
            yield ["python","run.py"],json.dumps(pages),dict(stock=stock,writes=len(stock))


def accept(key, revision, data, runtime):
    if key < "32":
        return workbook_ok(key,revision,data)
    tree = unpack(data)
    original = unpack(materials(key)["project.zip"])
    locked = {"32":["request.py","inventory.json"],"33":["main.py"],"34":["services.py","run.py"]}
    if any(tree.get(n)!=original[n] for n in locked[key]):
        return False
    if not any(n.startswith("test") and n.endswith(".py") for n in tree):
        return False
    tests = runtime.run_command(tree, ["python", "-m", "unittest", "discover"])
    if tests.code or "Ran 0 tests" in tests.err or "OK" not in tests.err:
        return False
    return all(check_result(runtime.run_command(tree,argv,stdin),answer)
               for argv,stdin,answer in vectors(key,revision,True))
