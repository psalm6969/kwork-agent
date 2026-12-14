"""Internal bid estimates. No buyer message is constructed from management data."""
import re
from datetime import datetime, timezone



PRIVATE = re.compile(r"рентабельн|маржинальн|себестоим|чистая прибыль|наша прибыль|комиссия площадки|лимит вызовов|"
                     r"комисси\w* (?:площадк|сервис|бирж|kwork)|лимит\w* (?:модел|codex)|"
                     r"\bcodex\b|profitability|internal margin|platform fee", re.I)


def capabilities(agency):
    specialist = agency.intelligent
    guest = getattr(agency, "market_guest", None) or getattr(specialist, "guest", None)
    from .wasm import PythonGuest, RELEASE, MAX_INPUT, MAX_OUTPUT
    wasi = isinstance(guest, PythonGuest)
    return {
        "подтверждено": ["CSV, JSON, проверка таблиц Excel средствами Python",
                         "многофайловые Python-проекты, тесты и правки в изоляции"],
        "WASI": {"активен": wasi, "Python": RELEASE, "вход/выход байт": [MAX_INPUT, MAX_OUTPUT],
                 "ограничения": "стандартная библиотека, без сети и pip"},
        "Docker": {"проверенный образ доступен": getattr(agency, "container_ready", False),
                   "проверено на стенде": "Python 3.13, Node.js 22, npm build/test, офлайн idna 3.21 и semver 7.8.6",
                   "ограничения": "без сети, произвольные зависимости и заказ на Node целиком не подтверждены"},
        "не подтверждено": "pandas/openpyxl в госте, внешние сервисы, доступы клиента и произвольный npm/pip",
    }


def resources(agency):
    cfg = agency.store.settings()
    quota = getattr(agency.codex, "_quota_cache", None)
    windows = quota[1].get("quota", {}) if quota else {}
    with agency.store.connection() as db:
        slots = max(0, agency.store.active_limit(cfg) - agency.store.active_count(db))
    return {"free_slots": slots, "max_parallel_ai": cfg["max_ai_concurrency"], "daily_left": None,
            "reserve_pct": 0, "headroom_pct": {
                k: max(0, 100 - v["used_percent"]) for k,v in windows.items()
                if isinstance(v.get("used_percent"), (float, int))
                and (v.get("resets_at") or 0) > datetime.now(timezone.utc).timestamp()},
            "extra_rub": 0, "deadline_policy": "Оцени по объёму, ресурсам и условиям покупателя"}


def economics(agency, project, draft=None, estimate=None):
    """Unknown fee or effort stays unknown. Net is before labour, never profit."""
    price = (draft or {}).get("price", project.budget_max)
    days = (draft or {}).get("days")
    if type(price) is not int or price <= 0:
        price = None
    if type(days) is not int or days <= 0:
        days = None
    fee = 10 if agency.store.simulation and project.platform == "sandbox" else None
    net = price * (100-fee) if price and fee is not None else None
    estimate = estimate or {}
    def bounds(prefix):
        low, high = (estimate.get(prefix + suffix) for suffix in ("_low", "_high"))
        if type(low) is int and type(high) is int and 0 < low <= high:
            return [low, high]
        return None
    hours, calls = bounds("hours"), bounds("calls")
    limits = resources(agency) if estimate else {}
    risks = []
    if hours and days and hours[0] > 24 * days:
        risks.append("deadline")
    if limits.get("free_slots") == 0:
        risks.append("capacity")
    if any(v == 0 for v in limits.get("headroom_pct", {}).values()):
        risks.append("official_quota")
    return {"hours": hours, "calls": calls, "risks": risks,
            "net_hourly_kopecks": [net // h for h in reversed(hours)] if hours and net else None,
            "budget_rub": project.budget_max, "price_or_ceiling_rub": price,
            "fee_pct": fee, "net_before_labor_kopecks": net, "days": days,
            "net_per_day_kopecks": net // days if net and days else None}


GUIDANCE = (
    " Отклик не означает принятие заказа. Оцени срок самостоятельно. Отсутствие файла до переговоров "
    "или уточнимые вопросы не исключают предварительного предложения. При необходимости задай вопросы в нём. "
    "Не бери обязательств до уточнения. Если задача вне компетенции, нет безопасного пути или убыточна, откажись. "
    " Внутренняя оценка: сопоставь сложность, объём, сроки, цену после комиссии, доступные инструменты, "
    "слоты и остаток вызовов с затратами на исполнение, QA и правки. Укажи в reason оценку трудоёмкости, "
    "диапазон необходимых вызовов и экономический вывод. В estimate используй целые часы и вызовы, при нехватке данных null. Неизвестные расходы не считай нулём. "
    "Только в reason обсуждай маржу, комиссию площадки, инфраструктуру и лимиты. Покупателю — только "
    "объём, результат, цена, срок и уточнения. Не обещай непроверенных возможностей."
)
