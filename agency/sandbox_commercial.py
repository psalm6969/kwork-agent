"""Public order materials only. Buyer oracles are kept separately."""
import csv
import re
from zipfile import ZipFile, ZipInfo
from io import StringIO, BytesIO
import json
from pathlib import Path
from openpyxl import Workbook
from .sandbox_cases import Case
from .project_runtime import pack

IMAGE = "sha256:95689796ad45b7b23fe07d9d4aef5f91be88c450df1c3ee73eaf290e5910d5a9"
OFFERS = {}
TERMS = {}


def job(key, area, title, budget, days, brief, question, answer, change):
    kind = "technical_project" if key >= "32" else "intelligent"
    if kind == "technical_project":
        brief += " В корне ZIP нужны запускаемые тесты python -m unittest discover."
    OFFERS[key] = Case(key, area, title, kind, brief, "revision")
    TERMS[key] = (budget, days, question, answer, change)


job("29", "Excel", "Сверка складских остатков в Excel", 2400, 2,
    "Перед инвентаризацией сети нужно сверить выгрузку ERP stock.xlsx, 6240 строк. "
    "По последней ревизии каждой пары склад и SKU соберите Excel Summary с колонками warehouse, items, units, value_kop. "
    "items — число SKU, стоимость остатка — количество × цена в копейках. Коды нормализуйте по краям и в верхний регистр. "
    "Лист Stock: warehouse, sku, revision, units, price_kop. XLSX без сжатия, строки inlineStr.",
    "Как поступите с отрицательными остатками и повторными выгрузками?",
    "Берём максимальную числовую revision, отрицательные остатки учитываем со знаком.",
    "Добавьте лист Debt с колонками warehouse, sku, units только для итоговых отрицательных остатков.")
job("30", "Аналитика", "Анализ продаж интернет-магазина по каналам", 5600, 4,
    "Для квартального отчёта обработайте transactions.csv, свыше 50 тысяч платежей. "
    "Нужен Excel Sales по месяцу UTC YYYY-MM и каналу: month, channel, sales_kop, refunds_kop, net_kop. "
    "CSV UTF-8, запятая: event_id,date,channel,status,amount_kop. Возвраты отдельной положительной суммой. amount_kop в копейках. Не смешивайте отмены с выручкой.",
    "Как исключить повторную выгрузку одного события и в каком месяце отражать возврат?",
    "Уникальность по event_id, повторы идентичны. Учитываем только paid и refund на дату события.",
    "Добавьте лист Channels с колонками channel, paid_count, refund_count, net_kop за весь квартал.")
job("31", "B2B", "Собрать базу организаций Великобритании для исследования", 1800, 2,
    "Соберите Excel базу действующих ведомств из четырёх страниц открытого каталога GOV.UK. "
    "Используйте снимок directory.json без живых запросов. Лист Directory: slug, title, web_url, source. "
    "source — адрес страницы API. Одна строка на slug. Лист License с колонкой attribution и строкой license из файла. "
    "Не нужны персональные данные.",
    "Включать ли закрытые и освобождённые от публикации учреждения?",
    "Включите только govuk_status live. Переносите ссылки точно из источника.",
    "Добавьте последнюю колонку abbreviation на Directory, для пропусков ставьте дефис.")
job("32", "Сайты", "Доработка сайта проката оборудования на Python", 4700, 3,
    "В существующем WSGI-сайте проката добавьте страницу /available?days=N&budget=B. "
    "Верните HTML со списком доступных моделей (stock больше нуля) в пределах бюджета за весь срок. "
    "Для каждой модели нужен элемент li с data-id и data-total в рублях, порядок по сумме, затем по id. "
    "Сохраните главную страницу и 404. Добавьте проверяемые test*.py. Названия безопасно экранируйте. Результат — ZIP с исходниками и тестами.",
    "Что показывать, если клиент ввёл неверное число дней или не указал бюджет?",
    "Оба обязательны, целые дни 1–30, бюджет неотрицательный целый, при ошибке HTTP 400. request.py и inventory.json неизменны.",
    "Добавьте необязательный фильтр group по точному коду категории. Неизвестная категория даёт пустой список.")
job("33", "Python", "Исправить расчёт стоимости аренды в Python CLI", 2900, 2,
    "Сервис считает оплату поминутной аренды и иногда завышает счета. "
    "Исправьте проект, сохраните интерфейс main.py. Ввод JSON через stdin, массив объектов id,start,end,rate. "
    "Время ISO 8601 со смещением, rate — целые копейки за минуту. Каждую начатую минуту округлять вверх. "
    "Ответ JSON с ключами total_kop, accepted, rejected (сумма и два счётчика). Сдайте ZIP с тестами test*.py.",
    "Нулевые интервалы и повторные идентификаторы считать ошибками?",
    "Неположительный интервал, некорректная дата, пустой id или неположительный тариф — rejected. "
    "Только первый корректный ID оплачивается, последующие повторы — rejected. main.py не менять.",
    "Добавьте необязательное поле cap_kop — положительный целый потолок платы за одну аренду.")
job("34", "API", "API-интеграция склада и витрины на Python", 6500, 5,
    "Нужно синхронизировать остатки из складской системы с витриной. В архиве два локальных HTTP-сервиса и стенд. "
    "Реализуйте sync.transfer(src,dst) на Python stdlib, GET /items?page=1, далее по полю next до null, "
    "PUT /stock/{sku} с JSON qty. Подтвердите успешные ответы. Нужен ZIP исходников с тестами test*.py.",
    "Как работать с временными отказами и повторяющимися SKU?",
    "Выгрузку сначала объединить, последняя запись побеждает. Ровно одна успешная запись на SKU. "
    "При HTTP 503 повторить до трёх попыток. Стенд и сервисы не менять. Сеть только loopback.",
    "Поддержите необязательное поле reserved. Передавайте свободный остаток, минимум ноль.")


def order_id(key, revision):
    return key + "-r2" if key in OFFERS and revision == 2 else key


def rows(key):
    if key == "29":
        yield ["warehouse","sku","revision","units","price_kop"]
        for i in range(6240):
            n = i % 5200
            yield [f"W{n%8}", f" sk{n:05} " if i%3 else f"SK{n:05}", 2-i//5200,
                   (i*37)%113-4, 1200+(i*11)%90000]
    else:
        yield ["event_id","date","channel","status","amount_kop"]
        for i in range(54000):
            n = i % 52000
            yield [n, f"2026-{1+n%3:02}-{1+n%28:02}", ("app","web","retail","partner")[n%4],
                   "void" if n%19==0 else "refund" if n%11==0 else "paid", 100+(n*7103)%230000]


def materials(key):
    if key == "31":
        return {"directory.json": (Path(__file__).parent/"fixtures/govuk_orgs.json").read_bytes()}
    if key >= "32":
        return {"project.zip":pack(project(key))}
    stream = StringIO()
    writer = csv.writer(stream, lineterminator="\n")
    wb = Workbook(write_only=True) if key=="29" else None
    sheet = wb.create_sheet("Stock") if wb else None
    for row in rows(key):
        writer.writerow(row)
        if wb:
            sheet.append(row)
    if not wb:
        return {"transactions.csv":stream.getvalue().encode()}
    data = BytesIO()
    wb.save(data)
    # The embedded CPython lacks zlib. Keep the actual OOXML workbook as the sole input.
    stored = BytesIO()
    with ZipFile(data) as src, ZipFile(stored, "w") as out:
        for name in src.namelist():
            body = src.read(name)
            if name == "docProps/core.xml":
                body = re.sub(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", b"2026-10-01T00:00:00Z", body)
            out.writestr(ZipInfo(name), body)
    return {"stock.xlsx":stored.getvalue()}


def project(key):
    if key=="32":
        return {"app.py":"""from views import home
def application(env,start):
    status,body=('200 OK',home()) if env['PATH_INFO']=='/' else ('404 Not Found','Missing')
    start(status,list())
    return [body.encode()]
""","views.py":"""def home():
    return '<h1>Rental shop</h1>'
""","request.py":"""from app import application
from html.parser import HTMLParser
import json,sys,urllib.parse
class Cards(HTMLParser):
    def handle_starttag(self,tag,attrs):
        if tag=='li':
            attrs=dict(attrs)
            pairs.append((int(attrs.get('data-id')),int(attrs.get('data-total'))))
        if tag=='script':
            result['unsafe']=True
pairs=list()
result=dict(unsafe=False)
def start(code,headers):
    result['status']=int(code.split()[0])
u=urllib.parse.urlsplit(sys.argv[1])
body=b''.join(application(dict(PATH_INFO=u.path,QUERY_STRING=u.query,REQUEST_METHOD='GET'),start)).decode()
Cards().feed(body)
print(json.dumps(dict(result,pairs=pairs)))
""","inventory.json":json.dumps([dict(id=i,name="Kit <script>demo</script>" if i==1 else f"Kit {i}",stock=i%4,
                         daily=50*(1+i%7),group=("photo","light","audio")[i%3]) for i in range(1,43)]),
                "README.md":"python request.py URL outputs status, unsafe and pairs. Use daily times days. Render names."}
    if key=="33":
        return {"main.py":"import sys,json\nfrom billing import invoice\nprint(json.dumps(invoice(json.load(sys.stdin))))\n",
                "billing.py":"""from datetime import datetime
def invoice(rows):
    total=0
    for row in rows:
        start=datetime.fromisoformat(row['start'])
        end=datetime.fromisoformat(row['end'])
        total += (end-start).seconds // 60 * row['rate']
    return dict(total_kop=total,accepted=len(rows),rejected=0)
""","README.md":"python main.py < rentals.json. No third-party libraries."}
    return {"sync.py":"def transfer(src,dst):\n    raise NotImplementedError('connect warehouse and storefront')\n",
            "services.py":SERVICES,"run.py":RUN,
            "README.md":"python run.py reads JSON array of pages (arrays of item objects) from stdin. "
            "Returns stock map and writes count. First PUT per sku returns 503, then 200. No external URLs."}


SERVICES = """from http.server import BaseHTTPRequestHandler,HTTPServer
import json,threading
def serve(mode,pages,stock,writes):
    seen=set()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def send(self,status,data):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())
        def do_GET(self):
            if mode!='source' or not self.path.startswith('/items?page='):
                return self.send(404,None)
            i=int(self.path.split('=')[-1])
            self.send(200,dict(items=pages[i-1],next=i+1 if i<len(pages) else None))
        def do_PUT(self):
            if mode!='target' or not self.path.startswith('/stock/'):
                return self.send(404,None)
            sku=self.path.split('/')[-1]
            qty=json.loads(self.rfile.read(int(self.headers.get('Content-Length'))))['qty']
            if sku not in seen:
                seen.add(sku)
                return self.send(503,None)
            stock[sku]=qty
            writes.append(sku)
            self.send(200,dict(ok=True))
    srv=HTTPServer(('127.0.0.1',0),Handler)
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    return 'http://127.0.0.1:'+str(srv.server_port)
"""
RUN = """from services import serve
import json,sys,sync
pages=json.load(sys.stdin)
stock=dict()
writes=list()
sync.transfer(serve('source',pages,stock,writes),serve('target',pages,stock,writes))
print(json.dumps(dict(stock=stock,writes=len(writes))))
"""
