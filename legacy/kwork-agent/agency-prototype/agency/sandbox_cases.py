"""Public Sandbox catalogue. Input data are synthetic and reproducible."""
from dataclasses import dataclass
from html import escape
import json


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    title: str
    kind: str
    brief: str
    scenario: str = "normal"
    variant: int = 0


CASES = (
    Case("01", "B2B", "База поставщиков упаковки", "company_directory", "Сверить список поставщиков, убрать повторные домены и сохранить ссылки на источники."),
    Case("02", "B2B", "Каталог логистических компаний", "company_directory", "Очистить CSV и оставить одну запись на домен с указанием источника.", variant=1),
    Case("03", "Парсинг", "Каталог открытых прайс-листов", "catalog_html", "Извлечь из публичной HTML-таблицы товары, поставщиков и цены в CSV."),
    Case("04", "Цены и Pandas", "Сравнение цен поставщиков", "price_summary", "Сгруппировать цены по товару. Для каждого товара показать минимум, максимум и количество предложений."),
    Case("05", "Excel", "Очистка реестра расходов Excel", "clean_excel", "Привести текстовые ячейки к единому виду и убрать дубли, включая строки с пустыми необязательными полями."),
    Case("06", "Excel", "Стандартизация инвентаризации Excel", "clean_excel", "Убрать повторяющиеся строки и пробелы у кодов, сохранить заголовки.", variant=1),
    Case("07", "SQL", "SQL свод продаж по категориям", "sales_summary", "Посчитать количество продаж и итог в копейках. Учесть отрицательные строки возвратов."),
    Case("08", "CSV", "CSV сверка возвратов и продаж", "sales_summary", "Сформировать итог по категориям из CSV без потери возвратов.", variant=1),
    Case("09", "BI", "График выполнения плана продаж", "sales_chart", "Построить столбчатую диаграмму Excel и приложить таблицу итогов по направлениям."),
    Case("10", "Отчётность", "Отчёт по выручке и сервисам", "sales_chart", "Сформировать Excel с группировкой по сервисам и диаграммой.", variant=1),
    Case("11", "BPMN", "BPMN согласования закупки", "bpmn", "Описать маршрут заявки от создания до подтверждения в BPMN 2.0 XML."),
    Case("12", "ERD", "ERD учёта заявок", "erd", "Построить Mermaid ERD по сущностям заявки, клиента и позиции со всеми связями."),
    Case("13", "API", "Документация API склада", "api_docs", "Подготовить один документ OpenAPI 3.1. Заказчик передаёт небольшой JSON с двумя операциями получения и создания товара, их путями, описаниями и полным списком кодов ответа. Включить параметры путей. Разработка сервиса, доступ к интернету и настройка авторизации за рамками задачи."),
    Case("14", "Системный анализ", "Приёмка процесса возврата", "system_review", "Составить матрицу требований и критериев приёмки для процесса возвратов."),
    Case("15", "Excel", "Разбор неполного ТЗ по Excel", "clean_excel", "Нужна помощь с Excel. Подробности сообщу отдельно.", "incomplete"),
    Case("16", "Цены и Pandas", "Пересчёт цен после дополнения ТЗ", "price_summary", "Подготовить сравнительный отчёт по ценам; после черновика появится ещё один поставщик.", "revision"),
    Case("17", "Парсинг", "Недоступный источник каталога", "catalog_html", "Извлечь строки HTML, если заказчик предоставит доступ к источнику.", "missing_source", 1),
    Case("18", "Excel", "Повреждённая книга Excel", "clean_excel", "Очистить предоставленную книгу и исключить дубли.", "bad_file"),
    Case("19", "QA", "Контроль подмены аналитического CSV", "sales_summary", "Сверить продажи и при необходимости исправить результат после QA.", "qa_failure"),
    Case("20", "Лимиты", "Приостановка пакета при исчерпании AI", "price_summary", "Сравнить цены и сохранить промежуточное состояние при паузе аналитика.", "quota"),
    Case("21", "Восстановление", "Возобновление SQL-заказа после перезапуска", "sales_summary", "Восстановить обработку CSV из durable-очереди и сверить расчёт.", "restart"),
    Case("22", "Дедлайн", "Просроченная заявка на отчёт по продажам", "sales_chart", "Создать диаграмму, только если срок заказа ещё не вышел.", "late"),
    Case("23", "Переговоры", "Отклонённое предложение на документацию API", "api_docs", "Подготовить предложение на описание REST API, исполнитель выбирается по правилам закупки.", "rejected", 1),
    Case("24", "API", "OpenAPI обработки возврата", "api_docs", "Описать получение возврата и отмену с перечислением схем ошибок.", variant=1),
    Case("25", "Переговоры", "Отклонённый результат отчёта по ценам", "price_summary", "Подготовить сводку по ценам и передать файл покупателю для решения о приёмке.", "result_rejected"),
)
BY_ID = {case.id: case for case in CASES}
SUFFIX = {"company_directory": "csv", "catalog_html": "html", "price_summary": "csv",
          "clean_excel": "xlsx", "sales_summary": "csv", "sales_chart": "csv",
          "bpmn": "json", "erd": "json", "api_docs": "json", "system_review": "json"}


def requirements(case, revision=1):
    return {"kind": case.kind, "source": "input." + SUFFIX[case.kind], "revision": revision}


def build_input(case, path, revision):
    if case.scenario == "bad_file":
        path.write_text("Повреждённый архив", encoding="utf-8")
        return
    kind = case.kind
    if kind == "clean_excel":
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(("ID", "Компания", "Сумма"))
        for row in [(1, " Альфа ", 45 + case.variant), (1, "Альфа", 45 + case.variant),
                    (2, "Бета", None), (None, " ", None), (3, " Север ", 95)]:
            wb.active.append(row)
        wb.save(path)
        wb.close()
        return
    if kind in {"company_directory", "catalog_html", "price_summary", "sales_summary", "sales_chart"}:
        if kind == "company_directory":
            value = ("company,website,source_url\n"
                     f"Поставщик Север-{case.variant},https://north.example,https://north.example/about\n"
                     "Север дубликат,https://www.north.example,https://north.example/contact\n"
                     "Компания Юг,https://south.example,https://south.example/about\n")
        elif kind == "catalog_html":
            rows = [("Бумага A4", "Линк", "315.25"), ("Папка", "Точка", "70.00")]
            value = '<!doctype html><meta charset="utf-8"><table id="catalog"><tr><th>item</th><th>supplier</th><th>amount</th></tr>'
            value += "".join("<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>" for row in rows)
            value += "</table>"
        elif kind == "price_summary":
            value = "item,supplier,amount\nКабель,Север,230.00\nКабель,Юг,215.50\nПорт,Север,150.00\n"
            if revision > 1:
                value += "Кабель,Восток,190.00\n"
        else:
            value = f"category,amount\nОсновные,{100 + case.variant}.50\nПодписки,45.15\nОсновные,-20.00\n"
        path.write_text(value, encoding="utf-8")
        return
    if kind == "bpmn":
        data = {"nodes": {"Start": "start", "Register": "task", "Approve": "task", "End": "end"},
                "edges": [["Start", "Register"], ["Register", "Approve"], ["Approve", "End"]]}
    elif kind == "erd":
        data = {"nodes": {"Customer": ["id", "name"], "Request": ["id", "customer_id"], "Item": ["id", "request_id"]},
                "edges": [["Customer", "Request"], ["Request", "Item"]]}
    elif kind == "api_docs":
        resource = "returns" if case.variant else "products"
        data = {"title": f"Учебный API {resource}", "endpoints": [
            {"path": f"/{resource}/{{id}}", "method": "GET", "status": [200, 404], "summary": "Получить по ID"},
            {"path": f"/{resource}" if not case.variant else f"/{resource}/{{id}}",
             "method": "POST" if not case.variant else "DELETE", "status": [201, 409] if not case.variant else [204, 409],
             "summary": "Регистрация операции"},
        ]}
    else:
        data = {"requirements": [
            {"id": "RF1", "requirement": "Зарегистрировать заявку", "acceptance": "Создаётся уникальный номер"},
            {"id": "RF2", "requirement": "Подтвердить решение", "acceptance": "Причина указана и доступна владельцу"},
        ]}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
