from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from kwork_agent.analysis import demo_analysis
from kwork_agent.config import Config, Profile
from kwork_agent.llm import InvalidResult, LLM, LimitReached
from kwork_agent.models import Draft, Order
from kwork_agent.service import Agent
from kwork_agent.store import Store

PROFILE = Path(__file__).resolve().parents[1] / "profile.yaml"


def make_order(project_id=123, **changes):
    values = dict(url=f"https://kwork.ru/projects/{project_id}/view", title="Свести данные",
                  description="Очистить три файла Excel и сверить сумму", budget_rub=9000,
                  responses=3, received_at=datetime.now(UTC))
    return Order(**(values | changes))


def make_agent(tmp_path, client, **kwargs):
    config = Config(_env_file=None, db_path=tmp_path / "agent.sqlite3", profile_path=PROFILE, **kwargs)
    store = Store(config.db_path)
    return Agent(config, store, LLM(config, store, client))


@pytest.mark.asyncio
async def test_demo_notification_once_and_preferences_persist(tmp_path):
    async def notify(record):
        assert record.order.demo
        assert record.rank.score >= 65
        assert "Excel" in record.draft
        return 42

    async with httpx.AsyncClient() as client:
        first = make_agent(tmp_path, client)
        result = await first.run(notify)
        assert len(result) == 1
        assert first.store.record(result[0].order.project_id).state == "sent"
        first.store.set_pref("monitoring", False, first.config.models[0])
        restarted = make_agent(tmp_path, client)
        assert not restarted.prefs().monitoring
        assert not await restarted.run(notify, force=True)


@pytest.mark.asyncio
async def test_ambiguous_delivery_does_not_repeat(tmp_path):
    async def timed_out(record):
        raise TelegramNetworkError(SendMessage(chat_id=1, text="demo"), "timeout")

    async with httpx.AsyncClient() as client:
        agent = make_agent(tmp_path, client)
        assert not await agent.run(timed_out)
        record, = agent.store.recent()
        assert record.state == "uncertain"
        assert not await agent.run(timed_out)


@pytest.mark.asyncio
async def test_api_cache_call_limit_and_two_stage_pipeline(tmp_path):
    calls = []

    def endpoint(request):
        import json

        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer testing"
        data = json.loads(request.content)
        calls.append(data)
        assert data["model"] == "test-model"
        assert data["max_tokens"] == 1100
        analysis = "ai_feasibility" in data["messages"][0]["content"]
        response = demo_analysis() if analysis else Draft(
            text="Объединю три Excel-файла и сверю итог по каждому месяцу."
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": response.model_dump_json()}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        agent = make_agent(tmp_path, client, source="manual", llm_mode="api", llm_models="test-model",
                           llm_api_key="testing", llm_calls_per_day=2)
        first = make_order()
        assert agent.store.ingest([first, make_order(124, title="Новый проект")]) == 2
        result = await agent.run(force=True)
        assert len(result) == 1
        assert len(calls) == 2
        record, = await agent.run(force=True)
        assert record.draft == result[0].draft
        assert len(calls) == 2
        with pytest.raises(LimitReached):
            await agent.regenerate(agent.store.record(record.order.project_id))


@pytest.mark.asyncio
async def test_price_validation_and_reservation_for_malformed_response(tmp_path):
    async def endpoint(request):
        return httpx.Response(200, json={"choices": [{"message": {"content":
            Draft(text="Объединю три файла. Стоимость 5 000 ₽.").model_dump_json()}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        agent = make_agent(tmp_path, client, source="manual", llm_mode="api",
                           llm_calls_per_day=10, llm_max_cost_per_call_usd=0.01, llm_daily_budget_usd=0.01)
        from kwork_agent.analysis import rank
        from kwork_agent.models import Record

        order = make_order()
        profile = Profile()
        analysis = demo_analysis()
        record = Record(order=order, analysis=analysis, rank=rank(order, analysis, profile))
        with pytest.raises(InvalidResult):
            await agent.llm.draft(record, profile, agent.prefs().model)
        with pytest.raises(LimitReached):
            await agent.llm.draft(record, profile, agent.prefs().model)


async def test_transient_llm_failure_retries_and_charges_each_attempt(tmp_path):
    requests = 0

    def endpoint(request):
        nonlocal requests
        requests += 1
        if requests == 1:
            raise httpx.ConnectError("offline stub", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"content": demo_analysis().model_dump_json()}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        agent = make_agent(tmp_path, client, source="manual", llm_mode="api", llm_calls_per_day=3)
        assert await agent.llm.analyze(make_order(), Profile(), agent.prefs().model) == demo_analysis()
        assert requests == 2
        with pytest.raises(LimitReached):
            await agent.llm.analyze(make_order(124, title="Другой проект"), Profile(), agent.prefs().model)
        assert requests == 2


def test_store_merges_partial_duplicates_and_reserves_caps_atomically(tmp_path):
    store = Store(tmp_path / "store.sqlite")
    first = make_order(description="", responses=None)
    assert store.ingest([first], ("cursor", 12)) == 1
    assert store.ingest([make_order()], ("cursor", 11)) == 0
    assert store.meta("cursor") == "12"
    enriched, = store.candidates(NOW := first.received_at)
    assert "Excel" in enriched.description
    assert enriched.received_at == NOW
    assert store.reserve("2026-11-26", 2, 10, 19)
    assert not store.reserve("2026-11-26", 2, 10, 19)
    assert store.reserve("2026-11-27", 2, 10, 19)


def test_price_update_invalidates_draft_when_buyer_asked(tmp_path):
    from kwork_agent.analysis import rank
    from kwork_agent.models import Record

    store = Store(tmp_path / "store.sqlite")
    order = make_order(description="Объединить три Excel-файла. Укажите стоимость в отклике.")
    store.ingest([order])
    analysis = demo_analysis()
    draft = "Подготовлю единый файл. Стоимость 7 500 ₽."
    record = Record(order=order, analysis=analysis, rank=rank(order, analysis, Profile()), draft=draft)
    assert store.save_new_record(record)
    assert store.claim_notice(order.project_id, "today", 1)
    store.finish_notice(order.project_id, "sent", 10)
    old = store.record(order.project_id)
    assert store.change_price(order.project_id, 7000)
    assert not store.mark(old, "prepared")
    assert not store.update_draft(old, draft)
    updated = store.record(order.project_id)
    assert updated.price == 7000
    assert not updated.draft
