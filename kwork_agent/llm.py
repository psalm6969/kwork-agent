import asyncio
import hashlib
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel

from . import analysis, proposals
from .config import Config, Profile
from .models import Analysis, Draft, Order, Record
from .store import Store


class LLMError(Exception):
    pass


class LimitReached(LLMError):
    pass


class InvalidResult(LLMError):
    pass


class LLM:
    def __init__(self, config: Config, store: Store, client: httpx.AsyncClient):
        self.config = config
        self.store = store
        self.client = client

    async def analyze(self, order: Order, profile: Profile, model: str) -> Analysis:
        if order.demo and self.config.llm_mode == "demo":
            return analysis.demo_analysis()
        return await self.request(Analysis, analysis.PROMPT, self.context(order, profile), model)

    async def draft(self, record: Record, profile: Profile, model: str, regenerate=False) -> str:
        order = record.order
        if record.analysis.blocked:
            raise InvalidResult("Проект помечен как неподходящий")
        if order.demo and self.config.llm_mode == "demo":
            return proposals.demo_draft(alternate=regenerate and record.draft != proposals.demo_draft(True).text).text
        permits_price = proposals.asks_price(order)
        context = self.context(order, profile)
        context.update(plan=record.analysis.plan, days=record.analysis.days,
                       previous=record.draft if regenerate else "")
        instruction = ("Заказчик явно просит цену. Укажи ровно " + str(record.price) + " ₽."
                       if permits_price else "Цена в тексте запрещена.")
        if regenerate:
            instruction += " Предложи новую формулировку, сохранив факты и объём работ."
        result = await self.request(Draft, proposals.PROMPT + "\n" + instruction, context, model,
                                    bypass=regenerate,
                                    validate=lambda draft: proposals.clean_draft(draft, order, record.price))
        return proposals.clean_draft(result, order, record.price)

    @staticmethod
    def context(order: Order, profile: Profile) -> dict:
        return {
            "order": order.model_dump(mode="json", exclude={"received_at", "url", "demo"}),
            "profile": profile.model_dump(mode="json"),
        }

    async def request[T: BaseModel](self, schema: type[T], prompt: str, context: dict, model: str,
                                   *, bypass=False, validate=None) -> T:
        c = self.config
        if c.llm_mode != "api":
            raise LLMError("Для реальных проектов требуется LLM_MODE=api")
        if model not in c.models:
            raise LLMError("Модель вне списка LLM_MODELS")
        payload = {
            "model": model,
            c.llm_token_limit_field: c.llm_max_output_tokens,
            "messages": [
                {"role": "system", "content": prompt + "\nВерни только JSON по схеме: " +
                 json.dumps(schema.model_json_schema(), ensure_ascii=False)},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
        }
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        if len(encoded) > c.llm_max_input_bytes:
            raise InvalidResult("Запрос больше LLM_MAX_INPUT_BYTES")
        endpoint = c.llm_base_url.rstrip("/") + "/chat/completions"
        key = hashlib.sha256(endpoint.encode() + b"\n" + encoded).hexdigest()
        if not bypass and (cached := self.store.cached(key)):
            result = schema.model_validate_json(cached)
            if validate:
                validate(result)
            return result
        api_key = c.llm_api_key.get_secret_value()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        cost = math.ceil((c.llm_max_cost_per_call_usd or 0) * 1_000_000)
        budget = math.floor(c.llm_daily_budget_usd * 1_000_000) if c.llm_daily_budget_usd else None
        count_limit = c.llm_calls_per_day
        if schema is Analysis:
            # Leave at least one reservation for drafting, even after transient failures.
            if count_limit >= 2:
                count_limit = max(1, count_limit * 2 // 3)
            if budget is not None and budget >= 2 * cost:
                budget = max(cost, budget * 2 // 3)
        for attempt in range(3):
            day = datetime.now(ZoneInfo(c.timezone)).date().isoformat()
            if not self.store.reserve(day, count_limit, cost, budget):
                raise LimitReached("Дневной лимит LLM исчерпан")
            wait = 2 ** attempt
            try:
                response = await self.client.post(endpoint, content=encoded, headers=headers)
            except httpx.TransportError:
                pass
            else:
                if response.is_success:
                    try:
                        content = response.json()["choices"][0]["message"]["content"].strip()
                        if content.startswith("```") and content.endswith("```"):
                            content = content.split("\n", 1)[1][:-3].strip()
                        result = schema.model_validate_json(content)
                        if validate:
                            validate(result)
                    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                        raise InvalidResult("LLM вернула неподходящий JSON или текст") from None
                    if not bypass:
                        self.store.cache(key, result.model_dump_json())
                    return result
                if response.status_code not in {408, 429, 500, 502, 503, 504}:
                    raise LLMError(f"Провайдер LLM отклонил запрос (HTTP {response.status_code})")
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isascii() and retry_after.isdigit():
                    if len(retry_after) > 2 or int(retry_after) > 30:
                        raise LLMError("Провайдер запросил длительную паузу") from None
                    wait = max(wait, int(retry_after))
            if attempt < 2:
                await asyncio.sleep(wait)
        raise LLMError("Провайдер LLM временно недоступен")
