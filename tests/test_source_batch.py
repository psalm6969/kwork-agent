import json
from datetime import datetime
import pytest
from openpyxl import load_workbook

from agency.intelligent import create_workbook
from agency.research import PublicResearch, ResearchError, verify_sources
from agency.quality import workbook_values, inspect_artifact


def test_resume_and_cross_check(tmp_path,monkeypatch):
    roots = ["https://a.test/search?q={query}","https://b.test/"]
    calls = []
    def request(self,url):
        calls.append(url)
        if url.endswith("robots.txt"):
            return 200,"text/plain",b"User-agent: *\nDisallow: /closed"
        if "/search" in url:
            return 200,"text/html",b'<a href="/catalog">sensor</a><a href="/closed">sensor</a><a href="https://other.test">sensor</a>'
        rows = "".join(f"<tr><td>T{i}</td><td>{100+i}</td><td>2026-04-02</td></tr>" for i in range(210))
        return 200,"text/html",("<table>"+rows+"</table>").encode()
    monkeypatch.setattr(PublicResearch,"_request",request)
    def crawl(stop=lambda:False):
        return PublicResearch(["a.test","b.test"]).batch(roots,["sensor"],tmp_path,stopped=stop)
    with pytest.raises(ResearchError,match="paused"):
        crawl(lambda:len(calls)>=2)
    data = json.loads(crawl().read_bytes())
    assert calls.count("https://a.test/search?q=sensor")==1
    assert all("/closed" not in u and "other" not in u for u in calls)
    assert len(data["records"])==210 and data["records"][2]["distinct_hosts"]==2
    assert data["failures"]
    path=tmp_path/"report.xlsx"
    rows=[["code","units","date","source"]]+[[f"T{i}",i+100,dict(date="2026-04-02"),roots[1]] for i in range(210)]
    create_workbook({"sheets":{"stock":rows}},path)
    book=load_workbook(path)
    assert book.active.auto_filter.ref=="A1:D211" and isinstance(book.active["C2"].value,datetime)
    book.close()
    assert not inspect_artifact(path,{})[0]
    actual=workbook_values(path)
    assert not verify_sources(actual,data["pages"])
    actual["stock"][1][1]=101
    assert verify_sources(actual,data["pages"])
    (tmp_path/data["pages"][0]["html_file"]).write_bytes(b"changed")
    with pytest.raises(ResearchError,match="mismatch"):
        crawl()


def test_network_limits(monkeypatch):
    import socket
    client=PublicResearch(["a.test","kwork.ru"])
    monkeypatch.setattr(socket,"getaddrinfo",lambda *a,**k:[(None,None,None,None,("127.0.0.1",443))])
    for url in ["https://a.test/","https://user@a.test/","https://kwork.ru/","http://a.test/"]:
        with pytest.raises(ResearchError):
            client._request(url)


def test_batch_to_wasi(tmp_path,monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from agency.agent_routes import DISCOVERY
    from agency.assessment import execution_spec
    from agency.codex import CodexResult
    from agency.intelligent import IntelligentOrders,PLAN
    from agency.orders import OrderExecutor
    from agency.store import Store
    from agency.wasm import PythonGuest,RUNTIME
    if not (RUNTIME/"dist/python.wasm").is_file():
        pytest.skip("WASI not installed")
    url="https://catalog.test/"
    def response(self,link):
        if link.endswith("robots.txt"):
            return 404,"",b""
        rows="".join(f"<tr><td>sensor-{i}</td><td>{i+1}</td></tr>" for i in range(80))
        return 200,"text/html",("<table>"+rows+"</table>").encode()
    monkeypatch.setattr(PublicResearch,"_request",response)
    class Protocol:
        async def run(self,route,prompt,schema):
            if schema==DISCOVERY:
                data=dict(sources=[url],keywords=["sensor"])
            elif schema==PLAN:
                data=dict(objective="catalog",developer="register",data="rows",qa="sources",research_keywords=["sensor"])
            else:
                data=dict(name="test",description="offline",code="""import json
rows=[["item","qty","url"]]
for item in json.load(open('/data/research.json'))['records']:
    rows.append(item['values']+item['sources'])
print(json.dumps(dict(sheets=dict(Stock=rows))))""")
            return CodexResult(data,"fixture","low",0,{})
    db=Store(tmp_path/"test.db",simulation=True)
    db.update(mode="sandbox")
    orders=OrderExecutor(tmp_path/"orders",db)
    worker=IntelligentOrders(orders,Protocol(),lambda *args:[],tmp_path/"tools",guest=PythonGuest())
    spec=execution_spec(SimpleNamespace(store=db,intelligent=worker,research_seeds=[url]),"XLSX sensors",[])
    orders.create("catalog","XLSX sensors",spec)
    result=asyncio.run(worker.run("catalog"))
    assert result.status=="qa_passed",result
    assert len(workbook_values(orders.verified_delivery("catalog"))["Stock"])==81


def test_organization_provenance():
    number="7707083893"
    a,b="https://a.test","https://b.test"
    pages=[dict(url=a,rows=[["ИНН","Название","Адрес"],["7707 083893","Example","North"]]),
           dict(url=b,rows=[["Статус","ИНН"],["Active",number]])]
    main=[["Компания","ИНН","Адрес"],["Example",number,"North"]]
    audit=[["ИНН","Статус","Источник 1","Источник 2","Количество источников"],[number,"Active",a,b,2]]
    book={"data":main,"evidence":audit}
    assert verify_sources(book,pages)==[]
    main.append(["Example","7707-083893","South"])
    assert "Duplicate" in verify_sources(book,pages)[0]
    main.pop()
    main[1]=[number,"Example","North"]
    assert verify_sources(book,pages)
    main[1]=["North",number,"Example"]
    assert verify_sources(book,pages)
    main[1]=["Example",number,"North"]
    audit[1][-1]=1
    assert verify_sources(book,pages)
    audit[1][-1]=2
    pages.append(dict(url="https://c.test",rows=[["ИНН","Статус"],[number,"Inactive"]]))
    assert "Conflicting" in verify_sources(book,pages)[0]
    pages.pop()
    audit[1][1]="Invented"
    assert verify_sources(book,pages)


def test_directory_without_seeds(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from agency.assessment import execution_spec
    from agency.research import DIRECTORY,coverage
    from agency.wasm import PythonGuest
    guest=object.__new__(PythonGuest)
    agency=SimpleNamespace(store=SimpleNamespace(settings=lambda:dict(mode="sandbox")),
                           intelligent=SimpleNamespace(guest=guest))
    spec=execution_spec(agency,"Реестр организаций в Excel",[])
    assert spec["seeds"]==[DIRECTORY]
    assert not execution_spec(agency,"Очистить Excel",[])
    assert execution_spec(agency,"Excel список компаний. Без формул, скрытых строк, макросов.",[])
    assert not execution_spec(agency,"Excel список компаний. Без формул, нужен макрос.",[])
    calls=[]
    def response(self,url):
        calls.append(url)
        if url.endswith("robots.txt"):
            return 404,"",b""
        index=1 if "number%5D=1" in url else 2
        item=dict(id="A"*19+str(index),attributes=dict(entity=dict(legalName=dict(name="E"+str(index)),
                  legalAddress=dict(country="FI"),status="ACTIVE")))
        return 200,"application/json",json.dumps(dict(data=[item],links=dict(next=url.replace("number%5D=1","number%5D=2") if index==1 else None))).encode()
    monkeypatch.setattr(PublicResearch,"_request",response)
    data=json.loads(PublicResearch(["api.gleif.org"]).batch(spec["seeds"],["robotics"],tmp_path).read_bytes())
    assert len(calls)==3 and "robotics" in calls[1]
    assert coverage(data,"organizations",4)["shortfall"]==2
    assert coverage(data,"ИНН",4)["candidates"]==0
