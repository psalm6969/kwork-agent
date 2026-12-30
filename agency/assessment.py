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
    universal = (getattr(specialist,"universal",False) and agency.store.simulation
                 and getattr(agency,"container_ready",False))
    return {
        "Universal Developer": ("Sandbox: CLI, Web, табличные артефакты CSV и XLSX, независимая проверка в изоляции."
                                if universal
                                else "Недоступен. Не обещать автономный поиск или произвольный стек."),
        "подтверждено": ["CSV, JSON, проверка таблиц Excel средствами Python",
                         "многофайловые Python-проекты, тесты и правки в изоляции"],
        "поиск": ("Web Search и контролируемый HTTPS для публичных источников. Доступность сайтов, "
                  "подтверждение ЕГРЮЛ и достижимость объёма требуют проверки."
                  if universal and specialist.public_research else
                  "HTTPS по разрешённому каталогу, таблицы и JSON-LD" if getattr(agency,"research_seeds",()) else
                  "Поиск юрлиц по GLEIF (LEI). Не подтверждает ИНН, услуги и данные ЕГРЮЛ."),
        "технический маршрут": "ZIP до 80 текстовых файлов, 120000 байт, Python CLI с JSON-ответом. "
                               "Только локальные проверки. Не обещать Node-проекты, сеть или установку пакетов.",
        "WASI": {"активен": wasi, "Python": RELEASE, "вход/выход байт": [MAX_INPUT, MAX_OUTPUT],
                 "ограничения": "стандартная библиотека, без сети и pip"},
        "Docker": {"проверенный образ доступен": getattr(agency, "container_ready", False),
                   "web": "HTML/CSS/JS, локальный WSGI, Chromium QA. Без деплоя и внешней сети.",
                   "проверено на стенде": "Python 3.13, Node.js 22, npm build/test, офлайн idna 3.21 и semver 7.8.6",
                   "ограничения": "без сети, произвольные зависимости и заказ на Node целиком не подтверждены"},
        "не подтверждено": "pandas/openpyxl в госте, внешние сервисы, доступы клиента и произвольный npm/pip",
    }


def unsupported_stack(text):
    # A ban on macros in an output workbook does not request VBA.
    text = re.sub(r"\bбез\s+(?:(?:объединений|скрытых строк|формул|ссылок|внешних подключений)\s*,\s*)*макросов\b",
                  "",text,flags=re.I)
    return re.search(r"\b(?:vba|xlsm|dax|pandas|openpyxl|selenium|playwright|node\.?js|npm|django|flask)\b|макрос", text, re.I)


WEB = re.compile(r"лендинг|ленд[иі]нг|landing page|html|веб[- ]?страниц|одностранич|сайт с нуля",re.I)


def supports_offer(agency, text):
    from .engine import supported_for_auto
    if universal_cli(agency,text):
        limits = resources(agency)
        return bool(limits["free_slots"] and limits["headroom_pct"] and min(limits["headroom_pct"].values())>0)
    if unsupported_stack(text):
        return False
    registry = capabilities(agency)
    wasi = registry["WASI"]["активен"]
    if WEB.search(text):
        return registry["Docker"]["проверенный образ доступен"]
    if re.search(r"python|\.py\b|питон", text, re.I):
        # An explicit exclusion is not a requested integration. Keep positive mentions elsewhere.
        scope = re.sub(r"\b(?:без\s+внешних\s+(?:сервисов|api)|внешние\s+(?:сервисы|api)"
                       r"(?:\s+и\s+[а-яё-]+(?:\s+[а-яё-]+)?)?\s+не\s+(?:нужны|требуются))\b", "", text, flags=re.I)
        if re.search(r"телеграм|telegram|парсинг сайтов|внешн\w+ (?:сервис|api)|деплой|хостинг", scope, re.I):
            return False
        return wasi or registry["Docker"]["проверенный образ доступен"]
    return supported_for_auto("", text) or (wasi and bool(re.search(r"excel|xlsx", text, re.I)))


REGISTER = re.compile(r"организац|компани[йия]|юр(?:идическ|\s*лиц)|поставщик|предприяти|compan(?:y|ies)|suppliers?|organizations?",re.I)


def universal_cli(agency,text):
    runtime = getattr(agency,"intelligent",None)
    if not (getattr(runtime,"universal",False) and agency.store.simulation
            and getattr(agency,"container_ready",False) and getattr(runtime,"model",None)
            and agency.store.settings()["mode"]=="sandbox"):
        return False
    lower = re.sub(r"\bnode\.?js\b","",text,flags=re.I)
    return (not unsupported_stack(lower) and not re.search(r"hosting|хостинг|деплой|telegram|внешн|api\b|сервер",text,re.I)
            and bool(re.search(r"\bcli\b|stdin|командн\w+ строк",text,re.I))
            and bool(re.search(r"stdout|json|вывод|print",text,re.I)))


def execution_spec(agency, brief, names):
    worker = agency.intelligent
    if getattr(worker,"universal",False):
        if not (agency.store.simulation and agency.container_ready and agency.store.settings()["mode"]=="sandbox"):
            return None
        if not WEB.search(brief) and not universal_cli(agency,brief) and not unsupported_stack(brief):
            formats = re.findall(r"\b(?:xlsx|excel|csv)\b",brief,re.I)
            if formats and all(n.lower().endswith((".xlsx",".csv",".json",".txt",".tsv")) for n in names):
                return dict(runtime="universal",kind="technical_project",attachments=names,
                            deliverable="csv" if formats[-1].lower()=="csv" else "xlsx",
                            research=bool(not names or REGISTER.search(brief)))
        project = legacy_spec(agency,brief,names)
        if project and project["kind"]=="technical_project":
            return dict(project,runtime="universal")
        return None
    return legacy_spec(agency,brief,names)


def legacy_spec(agency, brief, names):
    from .intelligent import MARK
    from .kwork_exchange import allowed_file
    if universal_cli(agency,brief):
        if not names:
            return {"kind":"technical_project","greenfield":True}
        if len(names)==1 and names[0].lower().endswith(".zip") and allowed_file(names[0]):
            return {"kind":"technical_project","source":names[0]}
    if (WEB.search(brief) and not unsupported_stack(brief) and agency.intelligent
            and agency.store.settings()["mode"] in {"sandbox","full_auto","semi_auto"}
            and capabilities(agency)["Docker"]["проверенный образ доступен"]
            and all(n.endswith((".png",".jpg",".jpeg",".svg",".txt",".md",".json",".csv")) for n in names)
            and len({n.casefold() for n in names})==len(names)):
        from .project_runtime import safe, GuestError
        try:
            for n in names:
                if "/" in n or safe(n) != n:
                    return None
        except GuestError:
            return None
        return {"kind":"technical_project","web":True,"attachments":names}
    seeds = list(getattr(agency,"research_seeds",()))
    if not names and not seeds and REGISTER.search(brief):
        from .research import DIRECTORY
        seeds = [DIRECTORY]
    if (not names and seeds and not unsupported_stack(brief)
            and capabilities(agency)["WASI"]["активен"] and agency.intelligent
            and agency.store.settings()["mode"] in {"sandbox","semi_auto","full_auto"}
            and re.search(r"excel|xlsx|таблиц",brief,re.I)):
        return dict(kind="intelligent",attachments=[],deliverable="xlsx",discover_sources=True,
                    seeds=seeds,source_batch=128,organization_search=bool(REGISTER.search(brief)))
    if not names or not all(map(allowed_file, names)) or len(set(n.casefold() for n in names)) != len(names):
        return None
    text = brief.casefold()
    source = names[0] if len(names) == 1 else ""
    if unsupported_stack(text):
        return None
    complex_sheet = re.search(r"формул|несколько листов|сверк|объедин|группир|диаграм|аналит|отч[её]т", text)
    if source.lower().endswith(".xlsx") and not complex_sheet and ("дубл" in text or "пробел" in text):
        return {"kind": "clean_excel", "source": source}
    if not complex_sheet and source.lower().endswith(".csv") and "продаж" in text and ("свод" in text or "итог" in text):
        return {"kind": "sales_summary", "source": source}
    mode = agency.store.settings()["mode"]
    if not agency.intelligent or not (mode in {"full_auto", "semi_auto"} or mode == "sandbox" and agency.store.simulation):
        return None
    registry = capabilities(agency)
    wasi = registry["WASI"]["активен"]
    if source.lower().endswith(".zip") and re.search(r"python|\.py\b|питон", text):
        if wasi or registry["Docker"]["проверенный образ доступен"]:
            return {"kind": "technical_project", "source": source}
    if (wasi and len(names) <= 16 and re.search(r"excel|xlsx|таблиц|отч[её]т", text)
            and all(MARK.fullmatch(n) and n.lower().endswith((".csv", ".json", ".xlsx", ".tsv")) for n in names)):
        return {"kind": "intelligent", "attachments": names, "deliverable": "xlsx"}
    return None


def resources(agency):
    cfg = agency.store.settings()
    quota = getattr(agency.codex, "_quota_cache", None)
    windows = quota[1].get("quota", {}) if quota and quota[1].get("subscription_only") is True else {}
    from .codex import Codex
    if isinstance(agency.codex, Codex) and not agency.codex.has_fresh_quota():
        windows = {}
    with agency.store.connection() as db:
        slots = max(0, agency.store.active_limit(cfg) - agency.store.active_count(db))
    history = agency.store.query("""SELECT count(*) AS completed, sum(input_tokens) AS input_tokens,
        sum(output_tokens) AS output_tokens, sum(seconds) AS seconds FROM usage WHERE outcome='ok'""")[0]
    return {"free_slots": slots, "max_parallel_ai": min(3,cfg["max_ai_concurrency"]),
            "observed_model_usage": history,
            "quota_policy":"Только официальные окна подписки, без суточного лимита вызовов.",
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
    settings = agency.store.settings()
    fee = 10 if agency.store.simulation and project.platform == "sandbox" else settings.get("confirmed_fee_pct")
    if type(fee) is not int or not 0<=fee<=100:
        fee = None
    net = price * (100-fee) if price and fee is not None else None
    estimate = estimate or {}
    def bounds(prefix):
        low, high = (estimate.get(prefix + suffix) for suffix in ("_low", "_high"))
        minimum = 0 if prefix in ("hours", "calls") else 1
        if type(low) is int and type(high) is int and minimum <= low <= high and high > 0:
            return [low, high]
        return None
    hours, calls = bounds("hours"), bounds("calls")
    limits = resources(agency) if estimate else {}
    risks = []
    if hours and days and hours[1] > 24 * days:
        risks.append("deadline")
    if limits.get("free_slots") == 0:
        risks.append("capacity")
    if any(v == 0 for v in limits.get("headroom_pct", {}).values()):
        risks.append("official_quota")
    if agency.store.simulation is False and re.search(r"(?i)\b(?:python|javascript|node|cli|api|http|скрипт\w*)\b",project.title+" "+project.description):
        if limits.get("headroom_pct",{}).get("primary",0)<=0:
            risks.append("unverified_execution_capacity")
        elif not hours or not calls:
            risks.append("unestimated_effort")
        if not supports_offer(agency,project.title+" "+project.description):
            risks.append("no_verified_execution_route")
    units = agency.store.query("SELECT units FROM scout_connects WHERE platform=? AND project_id=?",
                               (project.platform,project.id))
    return {"hours": hours, "machine_hours": hours, "founder_minutes": bounds("founder_minutes"),
            "calls": calls, "model_calls": calls, "http_requests": bounds("http_requests"),
            "python_operations": bounds("python_operations"), "risks": risks,
            "connect_units": 1 if project.platform=="sandbox" else units[0]["units"] if units else None,
            "connect_cost_kopecks": 0 if project.platform=="sandbox" else None,
            "extra_cost_kopecks": None, "min_net_kopecks": settings.get("min_net_kopecks"),
            "deadline_hours": days*24 if days else None,
            "net_hourly_kopecks": [net // h for h in reversed(hours)] if hours and hours[0] and net else None,
            "budget_rub": project.budget_max, "price_or_ceiling_rub": price,
            "fee_pct": fee, "net_before_labor_kopecks": net, "days": days,
            "net_per_day_kopecks": net // days if net and days else None}


def decision(agency, project, row, *, owner_review=False):
    from .engine import eligible
    settings = agency.store.settings()
    ok, reason = eligible(project,settings)
    estimate = row.get("estimate") or {}
    financial = economics(agency,project,row.get("draft"),estimate)
    technical = row.get("technical") or {}
    safety = row.get("safety") or {}
    outlook = estimate.get("outlook")
    result = {"technical":{**technical, "score":row["score"]},
              "commercial":dict(outlook=outlook,reason=estimate.get("commercial_reason")),
              "safety":safety,"economics":financial}
    def finish(status, why):
        return {**result,"decision":status,"decision_reason":why}
    if not ok and project.budget_max is None:
        return finish("REVIEW",reason)
    if not ok:
        return finish("REJECT",reason)
    text = project.title+" "+project.description
    if re.search(r"\b(?:обязател\w*|только|must use)\s+(?:стек\s+)?(?:vba|xlsm|dax|selenium|django|flask)\b",text,re.I) and unsupported_stack(text):
        return finish("REJECT","Обязательная технология не поддерживается")
    if unsupported_stack(text):
        return finish("REVIEW","Требуется уточнить обязательность стека и доступность инструмента")
    if financial["net_before_labor_kopecks"] is not None and (
            financial["net_before_labor_kopecks"] < (settings.get("min_net_kopecks") or 0)):
        return finish("REJECT","Сумма после подтверждённой комиссии ниже установленного минимума")
    if safety.get("status") in ("uncertain","unsafe"):
        return finish("REVIEW","Требуется проверка допустимости")
    risks = set(financial["risks"])
    if owner_review and project.platform == "kwork" and settings["mode"] == "semi_auto":
        risks.discard("unestimated_effort")
    else:
        owner_review = False
    if technical.get("status") in ("uncertain","unsupported") or risks:
        return finish("REVIEW","Выполнимость или доступные ресурсы требуют проверки")
    if project.platform=="kwork" and financial["fee_pct"] is None:
        return finish("REVIEW","Не подтверждена комиссия")
    if outlook == "unviable" or (outlook == "uncertain" and not owner_review) or not row.get("draft"):
        return finish("REVIEW","Нужна проверка условий или экономики")
    if financial["days"] is None or financial["price_or_ceiling_rub"] is None:
        return finish("REVIEW","Не указаны цена или срок")
    if not settings["min_budget"] <= financial["price_or_ceiling_rub"] <= project.budget_max:
        return finish("REVIEW","Цена предложения вне согласованных границ")
    if outlook == "uncertain" or "unestimated_effort" in financial["risks"]:
        return finish("APPROVE","Только черновик. До отклика владелец проверяет трудоёмкость и рентабельность")
    return finish("APPROVE","Допустимо предварительное предложение")


GUIDANCE = (
    " Отклик не означает принятие заказа. Оцени срок самостоятельно. Отсутствие файла до переговоров "
    "или уточнимые вопросы не исключают предварительного предложения. При необходимости задай вопросы в нём. "
    "Не бери обязательств до уточнения. Оцени техническую выполнимость независимо от цены. "
    "score отражает только техническую выполнимость. technical и safety оцени отдельно. "
    "Экономическая неопределённость требует проверки. Не объявляй убыток по машинным часам. "
    "hours_low/high — машинные часы, founder_minutes_low/high — активное время владельца. "
    "При оценке до часа допустим диапазон 0–1. В модельных вызовах учти переговоры, разработку и QA. "
    "http_requests_low/high — загрузки, python_operations_low/high — операции без модели. "
    "Неизвестные значения заполняй null. Не используй ставку за час без заданного тарифа. "
    " Внутренняя оценка: сопоставь сложность, объём, сроки, цену после комиссии, доступные инструменты, "
    "слоты и доступность подписки с затратами на исполнение, QA и правки. calls_low/high — только "
    "обращения к моделям. HTTP-загрузки, строки, команды и проверки Python не расходуют вызовы модели. "
    "Учитывай пакетную обработку, не выдумывай пропускную способность. Неизвестная ставка труда "
    "не доказывает убыток. Укажи в reason оценку трудоёмкости, "
    "диапазон необходимых вызовов и экономический вывод. В estimate используй целые часы и вызовы, при нехватке данных null. Неизвестные расходы не считай нулём. "
    "Только в reason обсуждай маржу, комиссию площадки, инфраструктуру и лимиты. Покупателю — только "
    "объём, результат, цена, срок и уточнения. Не обещай непроверенных возможностей."
)
