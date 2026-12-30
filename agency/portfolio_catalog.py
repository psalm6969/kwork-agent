"""Verified demonstration references shared by bidding and delivery planning."""
import re


# These are capabilities from the five local cases. Account listing titles and IDs are separate.
CASES = {
    "01": ("Продажи маркетплейса в Excel", "01-marketplace-dashboard",
           "Книга Excel с выручкой, возвратами, ABC и контрольными расчётами SQL.",
           r"excel|xlsx|дашборд|abc|продаж", ("Analyst", "Sales", "Project Manager", "Data", "BI", "QA", "Finance")),
    "02": ("Мониторинг цен конкурентов", "02-competitor-monitoring",
           "Python и SQLite, итоговые XLSX и CSV. Источники в демо — собственные локальные витрины.",
           r"мониторинг цен|прайс|парсинг|сравн\w* цен|цен\w* конкурент", ("Scout", "Analyst", "Sales", "Project Manager", "Research", "Developer", "Data", "QA")),
    "03": ("Telegram-бот интернет-магазина", "03-telegram-shop-bot",
           "Каталог, корзина и заказы. Реальный Telegram в этом кейсе заменён тестовым транспортом.",
           r"telegram|телеграм|чат-бот", ("Analyst", "Sales", "Negotiator", "Project Manager", "Developer", "QA")),
    "04": ("Доработка и QA интернет-магазина", "04-website-improvement-qa",
           "Проверенный локальный кейс поиска, корзины, формы и мобильной вёрстки.",
           r"вёрст|верст|магазин|корзин|сайт|браузер", ("Analyst", "Sales", "Project Manager", "Developer", "QA")),
    "05": ("Системный анализ платформы заказов", "05-system-analysis",
           "Демонстрационная спецификация с BPMN, ERD, OpenAPI и контрактами событий.",
           r"системн\w+ анализ|bpmn|erd|uml|openapi|спецификаци|kafka", ("CEO", "Analyst", "Sales", "Negotiator", "Project Manager", "System Analyst", "QA")),
}


_WEB = r"(?:сайт|витрин|в[её]рст|pwa|веб[\s-]?(?:прилож|сервис)|wordpress|вордпресс|лендинг)"
_PYTHON = r"(?:\bpython\b|питон)"


def both(left, right):
    return rf"(?:{left}).{{0,120}}(?:{right})|(?:{right}).{{0,120}}(?:{left})"


_DIRECTION_PATTERNS = {
    "b2b": ("Сбор баз компаний и B2B-контактов", r"\bb2b\b|"
            + both(r"баз[ауы]|список|реестр|контакт", r"компан|поставщик|организаци|юрлиц")),
    "sheets": ("Excel и Google Таблицы", r"\b(?:excel|xlsx|csv)\b|гугл.{0,3}таблиц|google\s*(?:sheets|таблиц)"),
    "parsing": ("Парсинг сайтов", r"парсинг|парсер|" + both(r"извлеч|сбор|выгруз", _WEB + r"|\bhtml\b")),
    "python": ("Автоматизация Python", both(_PYTHON, r"скрипт|автоматиз|рутин")),
    "telegram": ("Telegram-боты", both(r"\btelegram\b|телеграм|\bтг\b", r"бот")),
    "python-fix": ("Исправление Python-кода", both(_PYTHON, r"ошибк|баг|исправ|доработ|отлад")),
    "web": ("Доработка сайтов", both(_WEB, r"доработ|исправ|правк|поправ|адаптив|сверст|разработ|созда|замен|оформл|разверн")),
    "web-qa": ("Тестирование сайтов", r"кроссбраузер|"
               + both(_WEB, r"провер|тестир|аудит|ошибк|баг|qa\b|юзабилити|usability")),
    "prices": ("Анализ цен конкурентов", both(r"сравн|монитор|анализ|конкурент", r"цен[ауые]?\b|прайс")),
    "dashboard": ("Дашборды Excel", both(r"\bexcel\b|\bxlsx\b", r"дашборд|dashboard|визуал|диаграмм")),
    "sql": ("SQL-запросы", r"\b(?:sql|postgresql|mysql|sqlite)\b"),
    "api": ("API-интеграции", r"\b(?:api|openapi|webhook)\b|" + both(r"\brest\b", r"crm|интеграц|событи|синхрон|web")),
    "docs": ("BPMN, ERD и техническая документация", r"\b(?:bpmn|erd|uml)\b|"
             r"матриц\w*\s+требован|техническ\w+\s+(?:задан|документаци)|описани\w+\s+(?:процесс|архитектур)"),
}
DIRECTIONS = {key: title for key, (title, _) in _DIRECTION_PATTERNS.items()}
_SERVICES = {key: re.compile(pattern, re.I | re.S) for key, (_, pattern) in _DIRECTION_PATTERNS.items()}


def service_directions(text):
    return tuple(key for key, rule in _SERVICES.items() if rule.search(text))


def matches_service(text):
    return bool(service_directions(text))


def priority_rank(row, priorities):
    directions = service_directions(f"{row['title']} {row['description']}") if priorities else ()
    category = (row["category"] or "").casefold()
    return next((index for index, key in enumerate(priorities)
                 if key in directions or category in {key, DIRECTIONS.get(key, key).casefold()}), len(priorities))


def relevant(text, limit=2):
    """Return compact facts, without local paths or references to unrelated work."""
    return [{"title": title, "evidence": summary} for title, _, summary, pattern, _ in CASES.values()
            if re.search(pattern, text, re.I)][:limit]


def for_role(role):
    return [title for title, _, _, _, roles in CASES.values() if role in roles]
