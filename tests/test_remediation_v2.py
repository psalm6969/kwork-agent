"""Offline confirmation of the audit fixes through production classes."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agency import kwork, kwork_exchange, release
from agency.acquisition import draft_for
from agency.engine import Agency
from agency.kwork import Kwork, parse_balance
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor
from agency.platform import MarketplaceRef, PlatformError, Project, ProjectPage
from agency.store import Store, now
from agency.telegram import Telegram
from stage0_kwork_read import BASE, open_page


def test_expected_archetypes_and_fees_do_not_imply_a_confirmed_sale():
    data = Project("sandbox", "6", "", "Очистить Excel", "Очистить дубликаты в Excel из 100 строк", 1000, 1500)
    from dataclasses import replace

    from agency.store import DEFAULTS

    big = replace(data, description="Очистить дубликаты в Excel из 95 разнородных файлов под срок один час")
    assert draft_for(data, DEFAULTS, 3000)[0] == 95
    assert draft_for(big, DEFAULTS, 3000)[0] < 85
    assert draft_for(replace(data, budget_max=3001), DEFAULTS, 3000)[0] == 95
    good = parse_balance("Доступно коннектов: 8\nБесплатных коннектов: 2\nПлатных коннектов: 6")
    assert (good.free, good.paid, good.total) == (2, 6, 8)
    assert parse_balance("Бесплатных коннектов: 2\nПлатных коннектов: 6\nДоступно коннектов: 3").note


def test_order_exchange_and_ledger_in_production_chromium(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    store = Store(tmp_path / "db")
    marker = tmp_path / "stop.flag"
    monkeypatch.setattr(release, "version", lambda: "synthetic-version")
    caps = {"list_orders", "inbox", "read_order", "read_conversation", "send_order_message",
            "download_order_attachment", "upload_order_file", "deliver_order_file"}
    store.update(mode="semi_auto", mvp_verified=True, release={
        "version": "synthetic-version", "capabilities": {"kwork": list(caps)},
        "platform_permissions": {"kwork": {cap: {"evidence": "local fixture", "valid_until": "2099-01-01T00:00:00+00:00"}
                                           for cap in caps}},
    })
    permit = release.permits_kwork(store, marker, modes={"semi_auto"}, writes=True)
    adapter = Kwork(tmp_path, permit=permit)
    agency = Agency(store, [adapter], stop_file=marker, orders=OrderExecutor(tmp_path / "orders", store))
    bridge = MarketOrders(agency)
    ref = MarketplaceRef("17", "/track?id=17", "Пример")
    thread = MarketplaceRef("test-user", "/inbox/test-user", "Пример")
    visited = []
    contexts = set()
    state = "active"
    receipt = ""
    controls = """<div data-message-id="m1" data-direction="inbound"><span data-message-text>Уточнение</span></div>
           <form><textarea></textarea><button type="button" id="send">Отправить</button></form>
           <script>
           document.querySelector('#send').onclick = () => {
             let node = document.createElement('div');
             node.dataset.messageId = 'm2'; node.dataset.direction = 'outbound';
             node.textContent = document.querySelector('textarea').value;
             document.querySelector('main').append(node);
           };
           </script>"""
    upload = """<form id="delivery"><input type="file"><button type="button">Сдать заказ</button></form>
      <script>document.querySelector('#delivery button').onclick = () => {
        if (document.querySelector('input').files.length !== 1) return;
        const line = document.createElement('p'); line.textContent = 'Заказ отправлен на проверку';
        document.querySelector('main').append(line);
      };</script>"""

    def intercepted(page, path):
        if page.context not in contexts:
            contexts.add(page.context)

            def serve(route):
                relative = route.request.url.removeprefix(BASE)
                visited.append(relative)
                if relative == "/fixture.csv":
                    route.fulfill(status=200, headers={"Content-Disposition": 'attachment; filename="input.csv"'},
                                  content_type="text/csv", body="name,amount\nexample,10\n")
                    return
                pages = {
                    "/manage_orders": '<main><a href="/track?id=17">Пример</a></main>',
                    "/inbox": '<main><a href="/inbox/test-user">Пример</a></main>',
                    "/inbox/test-user": f"<main>{controls}</main>",
                    "/track?id=17": f"""<main data-order-id="17" data-order-state="{state}" data-price-kopecks="10000" data-net-kopecks="10000">
                       <div data-order-brief>Сделать сводку продаж и проверить итог по CSV.</div>
                       <a data-attachment-id="a1" href="/fixture.csv" download="input.csv">input.csv</a>
                       <script>
                       document.querySelector('[data-attachment-id]').onclick = (event) => {{
                         event.preventDefault();
                         const link = document.createElement('a');
                         link.href = 'data:text/csv,category%2Camount%0Aexample%2C10%0A';
                         link.download = 'input.csv'; link.click();
                       }};
                       </script>
                       {controls}{upload}{receipt}</main>""",
                }
                route.fulfill(status=200 if relative in pages else 404, content_type="text/html; charset=utf-8",
                              body=pages.get(relative, "Fixture not found"))
            page.context.route("**/*", serve)
        open_page(page, path)

    monkeypatch.setattr(kwork, "open_page", intercepted)
    monkeypatch.setattr(kwork_exchange, "open_page", intercepted)

    async def check():
        nonlocal state, receipt
        marker.touch()
        denied = (
            adapter.list_orders, adapter.inbox, lambda: adapter.read_order(ref), lambda: adapter.read_conversation(thread),
            lambda: adapter.send_order_message(thread, "Ответ", lambda *_: None),
            lambda: adapter.download_order_attachment(ref, kwork_exchange.MarketplaceAttachment("a1", "input.csv"),
                                                      tmp_path / "input.csv", lambda: None),
        )
        artifact = tmp_path / "result.csv"
        artifact.write_text("total\n10\n", encoding="utf-8")
        for operation in (*denied, lambda: adapter.deliver_order_file(ref, artifact, lambda: None)):
            with pytest.raises(PlatformError, match="канал"):
                await operation()
        assert not visited
        marker.unlink()
        assert await bridge.refresh("kwork", "order") == 1
        assert await bridge.refresh("kwork", "thread") == 1
        details = await bridge.refresh_details("kwork", "order", "17")
        assert details.brief and details.observed_state == "active"
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "unpaid"}]
        assert (await adapter.read_conversation(thread)).messages[0].direction == "inbound"
        assert (await adapter.send_order_message(thread, "Ответ", lambda seen: assert_baseline(seen))).state == "confirmed"
        download = await adapter.download_order_attachment(ref, details.attachments[0], tmp_path / "input.csv", lambda: None)
        assert download.state == "confirmed" and "example" in (tmp_path / "input.csv").read_text()
        intake = await bridge.advance("kwork", "17")
        assert intake["state"] == "approval_required"
        assert bridge.actions.decide(intake["actions"][0], True, 123)
        assert (await bridge.execute_approved(intake["actions"][0])).state == "confirmed"
        assert (await bridge.advance("kwork", "17"))["state"] == "queued"
        assert await agency.process_one({"order"})
        delivery = await bridge.advance("kwork", "17")
        assert delivery["state"] == "approval_required"
        assert bridge.actions.decide(delivery["action"], True, 123)
        assert (await bridge.execute_approved(delivery["action"])).state == "confirmed"
        guards = []
        assert (await adapter.deliver_order_file(ref, artifact, lambda: guards.append(now()))).state == "confirmed"
        assert len(guards) == 2
        state = "changes_requested"
        assert (await bridge.refresh_details("kwork", "order", "17")).observed_state == "changes_requested"
        artifact.write_text("total\n11\n", encoding="utf-8")
        assert (await adapter.deliver_order_file(ref, artifact, lambda: None)).state == "confirmed"
        state = "accepted"
        await bridge.refresh_details("kwork", "order", "17")
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "unknown"}]
        receipt = ('<span data-ledger-id="tx1" data-payment-state="confirmed" data-ledger-kind="income" '
                   'data-amount-kopecks="10000">Оплата отражена</span>')
        for _ in range(2):
            await bridge.refresh_details("kwork", "order", "17")
        assert store.query("SELECT kind,amount_kopecks FROM market_finance") == [{"kind": "income", "amount_kopecks": 10000}]
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "confirmed"}]

    asyncio.run(check())


def assert_baseline(seen):
    assert seen == ["m1"]


def test_mutable_source_replays_overlapping_head_after_restart(tmp_path):
    marker = tmp_path / "stop.flag"
    db = tmp_path / "db"
    seen = []

    class Source:
        name = "sandbox"
        stop = True
        cards = ("6", "5", "4", "3")

        async def scan_page(self, cursor, *, order):
            seen.append(cursor)
            start = int(cursor or 0)
            if self.stop:
                marker.touch()
            projects = tuple(Project("sandbox", key, "", "Парсинг сайтов", budget_max=850)
                             for key in self.cards[start:start + 2])
            return ProjectPage(projects, str(start + 2) if start + 2 < len(self.cards) else None)

    source = Source()
    asyncio.run(Agency(Store(db, simulation=True), [source], stop_file=marker).scan())
    marker.unlink()
    source.stop = False
    source.cards = ("7", "4", "5", "3")
    store = Store(db, simulation=True)
    run = Agency(store, [source], stop_file=marker)
    asyncio.run(run.scan())
    assert set(row["id"] for row in store.query("SELECT id FROM projects")) == {"3", "4", "5", "6", "7"}
    assert seen == [None, None, "2"] and run.last_scout_report.resumed


def test_notification_replayed_after_transport_failure(tmp_path):
    async def check():
        db = tmp_path / "db"
        store = Store(db)
        store.update(telegram_event_cursor=0)
        store.event("Тест", "Операция требует внимания")
        first = Telegram("123456:LOCALTEST", 1, Agency(store, []), None, operator_only=True)
        first.bot.send_message = AsyncMock(side_effect=OSError("offline"))
        try:
            await first.notifications()
            assert store.settings()["telegram_event_cursor"] == 0
            assert store.query("SELECT state FROM telegram_deliveries") == [{"state": "pending"}]
        finally:
            await first.bot.session.close()
        second = Telegram("123456:LOCALTEST", 1, Agency(Store(db), []), None, operator_only=True)
        second.bot.send_message = AsyncMock()
        try:
            await second.notifications()
            await second.notifications()
            second.bot.send_message.assert_awaited_once()
            assert store.query("SELECT state,attempts FROM telegram_deliveries") == [{"state": "delivered", "attempts": 2}]
        finally:
            await second.bot.session.close()
    asyncio.run(check())


def test_unknown_action_blocks_revised_payload_until_confirmed(tmp_path):
    from agency.approvals import Actions

    store = Store(tmp_path / "db")
    actions = Actions(store)
    first = actions.request("kwork", "delivery", "17", {"name": "old.csv"})
    replacement = actions.request("kwork", "delivery", "17", {"name": "new.csv"})
    assert actions.decide(first, True, 123) and actions.decide(replacement, True, 123)
    actions.begin(first, lambda: True)
    store.recover()
    with pytest.raises(PermissionError, match="сверить"):
        actions.begin(replacement, lambda: True)
    assert [row["state"] for row in store.query(
        "SELECT state FROM external_action_history WHERE id=? ORDER BY seq", (first,))] == [
        "pending", "approved", "executing", "unknown"]
    assert actions.reconcile(first, "Синтетическая квитанция")
    actions.begin(replacement, lambda: True)


def test_production_journal_keeps_metadata_and_sandbox_keeps_fixture_context(tmp_path):
    from agency.dag import RuntimeJournal

    for simulation in (False, True):
        store = Store(tmp_path / str(simulation), simulation=simulation)
        journal = RuntimeJournal(store)
        key = journal.codex_context("fixture", "low", "test@example.invalid", {"type": "object"})
        journal.codex_update(key, result='{"private":"test@example.invalid"}', state="done")
        saved = store.query("SELECT prompt,result FROM codex_runs WHERE id=?", (key,))[0]
        assert ("test@example.invalid" in saved["prompt"]) == simulation
        assert ("test@example.invalid" in saved["result"]) == simulation
