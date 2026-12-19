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
