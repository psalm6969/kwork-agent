import asyncio
import json
import time

import pytest

from agency import toolbox
from agency.codex import Codex
from agency.research import ResearchError
from agency.research_browser import search_url
from agency.source_archive import SourceArchive
from agency.store import Store
from agency.toolbox import Toolbox
from agency.wasm import GuestError


def make_box(tmp_path, public=True, topic=None):
    archive = SourceArchive(Store(tmp_path/"research.sqlite",simulation=True),"test")
    return Toolbox(None,{},lambda:None,None,(),public,topic,archive=archive)


def test_public_batch_and_replay(tmp_path, monkeypatch):
    calls = []
    async def batch(model, topics):
        calls.append(topics)
        return {"sources":[{"url":"https://example.org/","snippet":"Untrusted"}]}
    monkeypatch.setattr(toolbox,"discover",batch)
    box = make_box(tmp_path)
    args = {"queries":["Public A","Public B","Public A"]}
    first = asyncio.run(box.invoke("search",args))
    assert calls == [["public a","public b"]]
    assert asyncio.run(make_box(tmp_path).invoke("search",args)) == first
    assert len(calls)==1
    assert not box.evidence
    with pytest.raises(GuestError):
        asyncio.run(box.invoke("search",{"queries":["user@example.org"]}))


def test_scoped_public_tools_and_checked_sources(tmp_path):
    box = make_box(tmp_path)
    box.web_search({"query":"topic","results":[{"url":"https://example.org/doc"}]})
    assert box.search_count == 1
    assert json.loads(asyncio.run(box.invoke("recall",{"term":"topic"}))) == ["https://example.org/doc"]
    for url in ("http://example.org/","https://kwork.ru/","https://user:pass@example.org/"):
        with pytest.raises((ResearchError,GuestError)):
            asyncio.run(box.invoke("page",dict(url=url,quote="",offset=0)))
    private = make_box(tmp_path,False,"cleared topic")
    assert not private.public
    assert not {"recall","browser"} & {t["name"] for t in private.specs}
    with pytest.raises(GuestError):
        asyncio.run(private.invoke("search",{"query":"unsanctioned"}))


def test_routing_ready_keeps_but_does_not_extend_quota():
    model = Codex("skills")
    stamp = time.monotonic()-40
    bucket = {"credits":{"hasCredits":False,"unlimited":False},"primary":{"usedPercent":10}}
    from agency.codex_probe import limits
    model._quota_cache = stamp,limits(bucket)
    model.notification({"method":"account/updated","params":{"authMode":"chatgpt","reason":"workspaceRoutingReady"}})
    assert model._quota_cache[0] == stamp
    bucket["primary"]["usedPercent"] = 22
    model.notification({"method":"account/rateLimits/updated","params":{"rateLimits":bucket}})
    assert model._quota_cache[0] == stamp
    assert model._quota_cache[1]["quota"]["primary"]["used_percent"] == 22
    model.notification({"method":"account/updated","params":{"authMode":"apikey"}})
    assert model._quota_cache is None


def test_browser_public_search_is_same_origin_get_only():
    page = "https://example.org/catalog/"
    form = {"action":"search","name":"q","method":"get"}
    assert search_url(page,form,"one & two") == page+"search?q=one+%26+two"
    for change in ({"method":"post"},{"action":"//other.example/"},{"action":"file:///tmp/"},{"name":""}):
        with pytest.raises(ResearchError):
            search_url(page,{**form,**change},"public")
    with pytest.raises(ResearchError):
        search_url(page,form,"private@example.org")
