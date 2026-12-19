import asyncio
import os
import pytest
from agency.project_runtime import pack, unpack, GuestError
from agency.web_qa import PLAN

ICON = '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24"><circle cx="10" cy="10" r="8"/></svg>'


def test_assets():
    data = {"Фото школы/Мой знак.svg": ICON}
    assert unpack(pack(data),web=True)==data
    for name in ("../а.svg","Ё /я.svg","CON .svg","я:а.svg","я\\ш.svg"):
        with pytest.raises(GuestError):
            pack({name:ICON})
    for bad in ('<script/>','<use href="x"/>','<path onload="run()"/>'):
        with pytest.raises(GuestError):
            pack({"а.svg":ICON.replace("</svg>",bad+"</svg>")})


@pytest.mark.skipif(os.getenv("AGENCY_TEST_ROOTLESS")!="1",reason="pinned image")
def test_web(tmp_path,monkeypatch):
    from agency.assessment import execution_spec
    from agency.engine import Agency
    from agency.intelligent import IntelligentOrders
    from agency.codex import CodexResult
    from agency.orders import OrderExecutor
    from agency.store import Store
    from agency.project_container import ContainerProject, IMAGE
    from playwright.async_api import BrowserType
    # Offline suite already enforces equivalent flags on all launches.
    launch = BrowserType.launch
    async def offline(self,**kwargs):
        assert "proxy-server" in kwargs["args"][0]
        kwargs.pop("args")
        assert kwargs.pop("channel")=="chromium"
        return await launch(self,**kwargs)
    monkeypatch.setattr(BrowserType,"launch",offline)
    class Fixture:
        async def run(self,task,prompt,schema,*,images=()):
            if schema==PLAN:
                data=dict(cases=[dict(criterion="submit",steps=[
                    dict(action=a,selector=b,value=c) for a,b,c in [
                    ("click","a",""),("url","","/#go"),("fill","input","fruit"),("click","button",""),("text","output","FRUIT")]])])
            elif images:
                assert len(images)==3 and all(i.startswith(b"\x89PNG") for i in images)
                data=dict(passed=True,reason="fixture")
            else:
                files={"index.html":"""<!doctype html><meta name="viewport" content="width=device-width"><img src="assets/Мой знак.svg"><a href="#go">Start</a><form id="go"><input required><button>Send</button></form><output></output><script src="site.js"></script>""",
                    "README.md":"Launch with Python WSGI","site.js":"""function options(){const o={};o.method="POST";o.body=document.querySelector("input").value;return o}document.querySelector("form").onsubmit=async e=>{e.preventDefault();document.querySelector("output").textContent=await (await fetch("/api/up",options())).json()}""",
                    "app.py":"""import json
def application(env,start):
    start("200 OK",[])
    return [json.dumps(env["wsgi.input"].read().decode().upper()).encode()]"""}
                data=dict(summary="web",limitations="",edits=[dict(path=n,text=t,delete=False) for n,t in files.items()],
                          commands=[dict(argv=["node","--check","site.js"],stdin="")])
            return CodexResult(data,"offline","low",0,{})
    store=Store(tmp_path/"test.db")
    store.update(mode="full_auto",mvp_verified=True)
    orders=OrderExecutor(tmp_path/"orders",store)
    flow=IntelligentOrders(orders,Fixture(),None,tmp_path/"lib",full_auto=True,project_runtime=ContainerProject(IMAGE,wsl=True))
    agency=Agency(store,[],orders=orders,intelligent=flow,external_writes=False,stop_file=tmp_path/"stop.flag")
    agency.container_ready=True
    assert execution_spec(agency,"landing page",[])["web"]
    home=orders.create("web","HTML uppercase form",execution_spec(agency,"HTML uppercase form",["Мой знак.svg"]))
    (home/"input/Мой знак.svg").write_text(ICON,encoding="utf8")
    result=asyncio.run(flow.run("web"))
    assert result.status=="qa_passed",result
    assert len(list((home/"qa").glob("*.png")))==3
    assert "app.py" in unpack(orders.verified_delivery("web").data,web=True)
