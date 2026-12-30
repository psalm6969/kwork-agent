"""End-to-end CLI through Kwork and Chromium. All responses are local HTML fixtures."""
import asyncio
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from agency import main
from agency.browser_profile import BrowserProfile
from agency.kwork import Kwork
from agency.project_runtime import pack
from agency.release import BROWSER_WRITES
from agency.step_trial import TrialStore, run
from test_step_trial import Model, BRIEF, DEADLINE


def test_step_trial_browser_without_release(tmp_path, monkeypatch):
    with sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Requires local Playwright Chromium")
    store = TrialStore(tmp_path/"agency.sqlite3")
    store.update(cold_start=True)
    store.confirm_kwork_connects(25, "2099-01-01", source="fixture")
    store.write("INSERT INTO live_offer_slot VALUES(1,'99','previous')")
    archive = pack({"main.py":"print(0)"})
    events = []
    model = Model()
    for name, value in (("ROOT",tmp_path),("STATE",tmp_path),("STOP",tmp_path/"stop.flag")):
        monkeypatch.setattr(main, name, value)
    monkeypatch.setattr(main, "Codex", lambda *a, **kw: model)
    monkeypatch.setattr(main, "Kwork", lambda **kw: Kwork(tmp_path, **kw))
    monkeypatch.setattr(main, "read_config", lambda: {"TELEGRAM_OWNER_ID":"1"})
    title = "Доработать скрипт Python"
    link = f'<a href="/projects/42/view">{title}</a>'
    sent = False
    paid = False
    clarified = False

    def respond(route):
        path = route.request.url.removeprefix("https://kwork.ru")
        if path == "/projects?c=all":
            html = f"""
            <div class="projects-filter__rubrics-switcher"><input type="radio" name="rubricsType" value="all" checked></div>
            <div class="custom-switcher__header"><div class="custom-switcher__header-value">Все предложения</div>
            <div class="custom-switcher__list-item"></div></div>
            <article>{link}<div>Желаемый бюджет: 500</div><div>Осталось: 2</div></article>"""
        elif path == "/projects/42/view":
            html = f"<title>{title} - Kwork</title><app-want-page>{title}<p>{BRIEF}</p>Желаемый бюджет: 500 ₽</app-want-page>"
        elif path == "/offers":
            html = "Мои отклики "+link if sent else "<p>У вас пока нет откликов</p>"
        elif path == "/new_offer?project=42":
            html = """<form><div contenteditable=true placeholder="Напишите ответ">...</div>
                <div contenteditable=true placeholder="Введите название заказа">...</div><input type=tel>
                <div class="duration-select"><input class="vs__search"><span role=option>1 день</span></div>
                <button type="button" onclick="console.log('sent')">Предложить</button></form>"""
        elif path == "/inbox/77":
            html = """<main data-conversation-id="77" data-project-id="42">
                <div data-message-id="a" data-direction="inbound">Maybe</div>
                <form><textarea></textarea><button type="button" onclick="answer()">Отправить</button></form>
                <script>function answer(){let m=document.createElement('div');m.dataset.messageId='b';
                  m.dataset.direction='outbound';m.innerText=document.querySelector('textarea').value;
                  document.querySelector('main').appendChild(m);console.log('answered')}</script>"""
            if clarified:
                html += """<div data-message-id="b" data-direction="outbound">Уточните степень</div>
                           <div data-message-id="c" data-direction="inbound">Cube instead of square</div>"""
            html += "</main>"
        elif path == "/track?id=79":
            html = f"""<main data-order-id="79" data-order-state="{'closed' if paid else 'active'}"
                data-price-kopecks="50000" data-project-id="42" data-commission-kopecks="10000">
                <p data-order-brief>{BRIEF}</p>
                <a data-attachment-id="src" href="/client.zip">client.zip</a>"""
            if paid:
                html += """<p data-ledger-id="p" data-payment-state="confirmed" data-ledger-kind="income" data-amount-kopecks="50000">Оплата</p>
                <p data-ledger-id="q" data-payment-state="confirmed" data-ledger-kind="commission" data-amount-kopecks="10000">Комиссия</p>"""
            html += """<form><input type=file onchange="prepare(this.files[0])">
              <button type=button disabled onclick="submitWork()">Сдать работу</button></form>
              <script>let receipt;
              async function prepare(file){
                let bytes=await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
                let hash=Array.from(new Uint8Array(bytes), b=>b.toString(16).padStart(2,'0')).join('');
                receipt=document.createElement('p');
                Object.assign(receipt.dataset,{transferId:'t',transferState:'submitted',fileName:file.name,fileSha256:hash});
                receipt.innerText='Заказ отправлен на проверку';console.log('upload:'+hash);
                document.querySelector('button').disabled=false;
              }
              function submitWork(){document.querySelector('main').appendChild(receipt);console.log('delivered')}
              </script></main>"""
        elif path == "/client.zip":
            events.append("download")
            return route.fulfill(body=archive, content_type="application/zip",
                headers={"Content-Disposition":"attachment; filename=client.zip"})
        else:
            return route.abort()
        route.fulfill(content_type="text/html; charset=utf-8", body='<a href="/orders">Заказы</a>'+html)

    def launch(_, pw, *, accept_downloads=False):
        def observe(msg):
            nonlocal sent, clarified
            if msg.text == "sent":
                sent = True
            if msg.text == "answered":
                clarified = True
            if msg.text in ("sent","answered","delivered") or msg.text.startswith("upload:"):
                events.append(msg.text)
        ctx = pw.chromium.launch_persistent_context(user_data_dir=tmp_path/"profile", headless=True,
                chromium_sandbox=True, accept_downloads=accept_downloads)
        ctx.route("**/*", respond)
        ctx.on("console", observe)
        return ctx

    monkeypatch.setattr(BrowserProfile, "launch", launch)
    original = model.run
    async def reply(task, prompt, schema):
        if "Cube instead" in prompt:
            prompt = prompt.replace("Maybe","Earlier question")
        return await original(task, prompt, schema)
    monkeypatch.setattr(model, "run", reply)

    def step(command, **overrides):
        args = dict(command=command, project="42", live=True, semi_auto=True, fee=20,
                    acceptance=False, history=False, confirm=None, address=None, deadline=None)
        return asyncio.run(run(SimpleNamespace(**{**args, **overrides})))

    state = step("start")
    for _ in range(30):
        phase = state["phase"]
        if phase=="done":
            break
        if phase=="buyer":
            paid=True
        options = dict(ticket=state["ticket"], address={"order":"/track?id=79","inbox":"/inbox/77"}.get(phase),
                       deadline=DEADLINE if phase=="confirm" else None, confirm=state.get("confirm"),
                       acceptance="confirm" in state)
        try:
            state = step("next",**options)
        except Exception as exc:
            if exc.__context__:
                raise exc.__context__ from exc
            raise
        assert phase=="work" or phase!=state["phase"], (state, store.query("SELECT status,detail FROM offers"))
    assert state["phase"]=="done"
    report = tmp_path/"orders"/state["local"]/"output"/"project.zip"
    assert events==["sent","answered","download","upload:"+sha256(report.read_bytes()).hexdigest(),"delivered"]
    assert set(store.settings()["release"]["live_receipts"]["kwork"])==BROWSER_WRITES
    assert not store.settings()["mvp_verified"] and store.settings()["mode"]=="dry_run"
