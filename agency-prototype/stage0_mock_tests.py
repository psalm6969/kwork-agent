"""Synthetic tests against the two upstream source trees from the Stage 0 audit."""

import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import respx

from kwork.client import KworkClient as KeshaClient
from kworkapi import KworkClient as MobileClient
from kworkapi.auth import Session


SAMPLE_PROJECT = {"id": 901, "description": "Synthetic task, five days", "price": 1000}
SAMPLE_ORDER = {"id": 902, "status": "work"}


def test_kesha_reading_synthetic_project_and_orders(monkeypatch):
    async def run():
        client = KeshaClient(login="sample", password="sample")
        requests = AsyncMock(side_effect=[
            {"response": [SAMPLE_PROJECT]}, {"response": SAMPLE_PROJECT},
            {"response": [SAMPLE_ORDER]},
        ])
        monkeypatch.setattr(client, "request", requests)
        projects = await client.get_projects([41])
        assert projects[0].id == 901
        assert projects[0].description == SAMPLE_PROJECT["description"]
        assert projects[0].price == 1000
        assert (await client.project(id=901))["response"] == SAMPLE_PROJECT
        assert (await client.get_worker_orders())["response"] == [SAMPLE_ORDER]
        assert [call.args[1] for call in requests.await_args_list] == [
            "projects", "project", "workerOrders",
        ]

    asyncio.run(run())


def test_kesha_token_and_synthetic_send(monkeypatch):
    async def run():
        client = KeshaClient(login="sample", password="sample")
        request = AsyncMock(side_effect=[{"response": {"token": "test"}}, {"success": True}])
        monkeypatch.setattr(client, "request_with_body", request)
        assert await client.get_token() == await client.get_token() == "test"
        assert (await client.send_message(12, "Synthetic message"))["success"]
        assert [call.args[0] for call in request.await_args_list] == ["signIn", "inboxCreate"]
        assert request.await_args.kwargs["retry"] is False

    asyncio.run(run())


def test_kesha_offer_sequence_calls_final_step(monkeypatch):
    async def run():
        web = KeshaClient(login="sample", password="sample").web
        steps = Mock()
        for name in ("open_new_offer_page", "quick_faq_init", "create_offer_draft", "check_is_template", "create_exchange_offer"):
            method = AsyncMock(return_value={"success": True})
            steps.attach_mock(method, name)
            monkeypatch.setattr(web, name, method)
        monkeypatch.setattr(web, "_filtered_cookies", Mock(return_value={"csrf_user_token": "synthetic"}))
        assert (await web.submit_exchange_offer(
            project_id=901, description="Synthetic offer", kwork_duration=5,
            kwork_price=1000, kwork_name="Synthetic work",
        ))["success"]
        assert [call[0] for call in steps.mock_calls] == [
            "open_new_offer_page", "quick_faq_init", "create_offer_draft",
            "check_is_template", "create_exchange_offer",
        ]
        assert steps.create_exchange_offer.await_args.kwargs["want_id"] == 901

    asyncio.run(run())


def test_mobile_projects_worker_orders_and_submission_with_mock_server():
    async def run():
        base = "https://kwork-test.invalid/"
        with respx.mock(assert_all_called=True) as routes:
            expected = {
                "projects": [SAMPLE_PROJECT],
                "workerOrders": [SAMPLE_ORDER],
                "sendOrderForApproval": {"status": "review"},
            }
            for method, payload in expected.items():
                routes.post(base + method).mock(return_value=httpx.Response(
                    200, json={"success": True, "response": payload},
                ))
            async with MobileClient.from_session(Session(token="test", uad="test"), base_url=base) as client:
                assert (await client.exchange.projects())["response"] == [SAMPLE_PROJECT]
                assert await client.orders.worker() == [SAMPLE_ORDER]
                reply = await client.orders.send_for_approval(902)
                assert reply["response"]["status"] == "review"
            assert b"902" in routes.calls.last.request.content

    asyncio.run(run())
