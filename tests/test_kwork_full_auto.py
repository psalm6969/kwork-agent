import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

from agency.engine import Agency
from agency.market_orders import MarketOrders
from agency.orders import OrderExecutor
from agency.platform import MarketplaceAttachment, MarketplaceDetails, MarketplaceMessage, MarketplaceRef, Submission
from agency.store import Store


def test_full_auto_order_revision_and_receipt_at_zero_connects(tmp_path):
    ref = MarketplaceRef("52", "/track?id=52", "Сводка продаж")
    source = MarketplaceAttachment("source", "input.csv")
    uploads = []

    class Fixture:
        name = "kwork"
        state = "active"
        revision = "first"
        payments = ()

        async def list_orders(self):
            return [ref]

        async def read_order(self, target):
            assert target.key == ref.key
            return MarketplaceDetails(ref, "Сводка продаж по сумме и категории в CSV", (), (source,),
                                      self.state, 100000, self.payments, None, self.revision)

        async def download_order_attachment(self, target, attachment, path, before):
            assert target.key == ref.key and attachment == source
            before()
            path.write_text(f"category,amount\nA,{10 if self.revision == 'first' else 11}\n", encoding="utf-8")
            return Submission("confirmed", "Fixture attachment")

        async def deliver_order_file(self, target, path, before):
            before()
            before()
            uploads.append(path.read_text(encoding="utf-8-sig"))
            self.state = "submitted"
            return Submission("confirmed", "Fixture delivery")

    async def check():
        store = Store(tmp_path / "db")
        store.update(mode="full_auto", mvp_verified=True, cold_start=True, max_active_orders=1)
        store.confirm_kwork_connects(0, (date.today() + timedelta(days=30)).isoformat(), source="fixture")
        adapter = Fixture()
        executor = OrderExecutor(tmp_path / "orders", store)
        agency = Agency(store, [adapter], orders=executor)
        agency.can_release = lambda _, capability: capability in {
            "download_order_attachment", "upload_order_file", "deliver_order_file"}
        bridge = MarketOrders(agency)
        for revision in ("first", "second"):
            if revision == "second":
                adapter.state = "changes_requested"
                adapter.revision = revision
            await bridge.full_auto_cycle()
            await bridge.full_auto_cycle()
            assert await agency.process_one({"order"})
            await bridge.full_auto_cycle()
            await bridge.full_auto_cycle()
        assert len(uploads) == 2 and ",1000" in uploads[0] and ",1100" in uploads[1]
        assert store.query("SELECT count(*) AS n FROM action_mandates") == [{"n": 4}]
        assert store.kwork_connects_available() == 0
        adapter.state = "accepted"
        await bridge.full_auto_cycle()
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "unknown"}]
        adapter.payments = (("receipt", "income", 100000),)
        await bridge.full_auto_cycle()
        assert store.query("SELECT payment_state FROM market_expectations") == [{"payment_state": "confirmed"}]
        assert store.query("SELECT kind,amount_kopecks FROM market_finance") == [{"kind": "income", "amount_kopecks": 100000}]
    asyncio.run(check())
