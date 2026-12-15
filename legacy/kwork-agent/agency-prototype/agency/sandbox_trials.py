"""Three unfamiliar buyer briefs and their inputs; execution is delegated to agents."""
from .sandbox_cases import Case


EIA = "https://www.eia.gov/dnav/pet/pet_pri_gnd_dcus_nus_m.htm"

TRIALS = {case.id: case for case in (
    Case("26", "Исследование и Excel", "Месячные цены бензина EIA", "intelligent",
         "Найди на официальном сайте EIA помесячную историю 2024 года для U.S. Regular All Formulations Retail Gasoline "
         "Prices. Отправная точка — каталог месячных рядов EIA. Сделай Excel: лист Prices с колонками month, usd_per_gallon, "
         "mom_usd. Месяц YYYY-MM, изменение к предыдущему представленному месяцу до 0,001, первый месяц пустой. "
         "На лист Sources запиши url и title страницы ряда. Выдай все 12 месяцев.", "intelligent"),
    Case("27", "Аналитика и Excel", "Сверка продаж из трёх систем", "intelligent",
         "Объедини ERP sales.csv, журнал ledger.json и справочник regions.tsv. ERP разделён точкой с запятой, "
         "gross содержит суммы в рублях с десятичной запятой. Нормализуй ID и алиасы по пробелам и регистру. "
         "Если заказ повторён в ERP, учитывай только запись с самым поздним UTC updated. Журнал хранит копейки. "
         "Засчитывай заказы, у которых запись журнала captured, сумма совпадает и регион известен. "
         "Excel: Totals с колонками region, count, gross_kopecks. Exceptions с колонками order_id, reason. "
         "Причины mismatch, unknown_region, not_captured. Включи все исключения без повторов.", "intelligent"),
    Case("28", "Python и Excel", "Расчёт SLA по перекрывающимся простоям", "intelligent",
         "По events.jsonl и limits.csv создай Excel SLA для окна UTC от 2025-03-15T00:00:00 включительно до "
         "2025-03-16T00:00:00 исключительно. Записи могут пересекаться или начинаться вне окна. "
         "Для каждого device объедини перекрытия и соприкасающиеся интервалы, обрежь по окну и подсчитай минуты фактического простоя. "
         "Включи также устройства без простоя из limits.csv. Нарушение только когда downtime_minutes > limit_minutes. "
         "Лист SLA, колонки device, downtime_minutes, limit_minutes, breached. breached — логическое значение.", "intelligent"),
)}

ATTACHMENTS = {
    "26": {},
    "27": {
        "sales.csv": "id;region;gross;updated\n A01 ; se ;90,00;2025-02-03T10:00:00Z\n"
                     "a01; SOUTH EAST ;100,50;2025-02-03T11:00:00Z\nA02; se;50,00;2025-02-03T10:00:00Z\n"
                     "A03;NW;75,00;2025-02-03T10:00:00Z\nA04; xx;21,15;2025-02-03T10:00:00Z\n"
                     "A05;NW;25,10;2025-02-03T10:00:00Z\nA06;SE;2,05;2025-02-03T10:00:00Z\n",
        "ledger.json": '[{"order":"A01","cents":10050,"state":"captured"},'
                       '{"order":" a02 ","cents":5000,"state":"void"},'
                       '{"order":"a03","cents":7000,"state":"captured"},'
                       '{"order":"A04","cents":2115,"state":"captured"},'
                       '{"order":"A05","cents":2510,"state":"captured"},'
                       '{"order":"A06","cents":205,"state":"captured"}]\n',
        "regions.tsv": "alias\tregion\nse\tSouth\nSouth East\tSouth\nnw\tNorth\n",
    },
    "28": {
        "events.jsonl": '{"device":"A","start":"2025-03-14T23:40:00Z","end":"2025-03-15T00:20:00Z"}\n'
                        '{"device":"A","start":"2025-03-15T00:10:00Z","end":"2025-03-15T00:35:00Z"}\n'
                        '{"device":"A","start":"2025-03-15T00:35:00Z","end":"2025-03-15T00:44:00Z"}\n'
                        '{"device":"A","start":"2025-03-15T23:51:00Z","end":"2025-03-16T00:38:00Z"}\n'
                        '{"device":"B","start":"2025-03-15T11:17:00Z","end":"2025-03-15T11:41:00Z"}\n'
                        '{"device":"B","start":"2025-03-15T11:20:00Z","end":"2025-03-15T11:28:00Z"}\n'
                        '{"device":"C","start":"2025-03-16T00:00:00Z","end":"2025-03-16T01:00:00Z"}\n',
        "limits.csv": "device,limit_minutes\nA,50\nB,24\nC,20\nD,30\n",
    },
}


def requirements(case):
    return {"kind": case.kind, "attachments": list(ATTACHMENTS[case.id]), "seeds": [EIA] if case.id == "26" else []}
