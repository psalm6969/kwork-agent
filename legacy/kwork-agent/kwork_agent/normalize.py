import re
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from .models import Order, project_url

URL = re.compile(r'https://[^\s<>"]+')
BUDGET = re.compile(
    r"^(?:(?:желаемый|допустимый|максимальный)\s+)?(?:бюджет|цена)\s*(?:до\s*)?:?\s*(?:до\s*)?"
    r"([0-9][0-9 \u00a0\u202f]*)\s*(?:₽|руб\.?|RUB)", re.I
)
RESPONSES = re.compile(r"^(?:откликов|предложений)\s*:\s*(\d{1,7})", re.I)
PUBLISHED = re.compile(r"^(?:дата публикации|опубликован[оа]?)\s*:\s*(.+)$", re.I)
TITLE = re.compile(r"^(?:название|проект|новый проект(?: на kwork)?)\s*:\s*(.+)$", re.I)
CTA = {"открыть проект", "открыть заказ", "подробнее", "посмотреть проект",
       "перейти к проекту", "предложить услугу"}


def parse_publication(value: str, zone: ZoneInfo) -> datetime | None:
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        for pattern in ("%d.%m.%Y %H:%M", "%d.%m.%Y, %H:%M"):
            try:
                date = datetime.strptime(value, pattern)
                break
            except ValueError:
                continue
        else:
            return None
    return date if date.tzinfo else date.replace(tzinfo=zone)


def normalized_text(body) -> str:
    content = body.get_content()
    if not isinstance(content, str):
        return ""
    if body.get_content_subtype() != "html":
        return content
    soup = BeautifulSoup(content, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    for link in soup.find_all("a", href=True):
        direct = project_url(link["href"])
        label = link.get_text(" ", strip=True)
        link.replace_with(f"\n{label}\n{direct[1]}\n" if direct else label)
    for tag in soup(["br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4"]):
        tag.append("\n")
    return soup.get_text()


def parse_email(raw: bytes, sender: str, received: datetime, zone: ZoneInfo,
                auth_server: str = "") -> list[Order]:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    addresses = message.get_all("From", [])
    if (len(addresses) != 1 or addresses[0].defects or len(addresses[0].addresses) != 1
            or addresses[0].addresses[0].addr_spec.casefold() != sender.casefold()):
        return []
    if auth_server:
        auth = next((str(header) for header in message.get_all("Authentication-Results", [])
                     if str(header).split(";", 1)[0].strip().casefold() == auth_server.casefold()), "")
        domain = re.escape(sender.rsplit("@", 1)[-1])
        if not re.search(r"(?:^|;)\s*dmarc=pass\b[^;]*\bheader\.from=" + domain + r"(?:\s|;|$)", auth, re.I):
            return []
    for preference in (("html",), ("plain",)):
        body = message.get_body(preferencelist=preference)
        if body:
            orders = parse_text(normalized_text(body), str(message.get("Subject", "")), received, zone)
            if orders:
                return orders
    return []


def parse_text(text: str, subject: str, received: datetime, zone: ZoneInfo) -> list[Order]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    positions = {}
    for i, line in enumerate(lines):
        for url in URL.findall(line):
            if direct := project_url(url.rstrip(".,);]")):
                positions.setdefault(direct[0], (i, direct[1]))
    if not positions:
        return []

    # In digests each block ends with its project link. Deduplicate repeated links.
    results = []
    start = 0
    for i, url in positions.values():
        block = lines[start:i + 1]
        start = i + 1
        if len(positions) == 1:
            block = lines
        title = ""
        description = []
        budgets = []
        responses = None
        published = None
        for line in block:
            if match := TITLE.match(line):
                title = match[1].strip()
            elif match := BUDGET.match(line):
                digits = "".join(match[1].split())
                if len(digits) <= 9 and int(digits) <= 100_000_000:
                    budgets.append((line.lower().startswith(("допустимый", "максимальный")), int(digits)))
            elif match := RESPONSES.match(line):
                number = int(match[1])
                responses = number if number <= 1_000_000 else None
            elif match := PUBLISHED.match(line):
                published = parse_publication(match[1], zone)
            elif not URL.search(line) and line.casefold() not in CTA:
                description.append(re.sub(r"^описание:\s*", "", line, flags=re.I))
        if not title and len(positions) == 1 and (match := TITLE.match(subject)):
            title = match[1].strip()
        if not title and description:
            title = description.pop(0)
        if not title:
            title = f"Проект Kwork №{url.split('/')[-2]}"
        budget = max(budgets)[1] if budgets else None
        results.append(Order(url=url, title=title[:300], description="\n".join(description)[:8000],
                             budget_rub=budget, responses=responses, published_at=published,
                             received_at=received))
    return results


def internal_date(metadata: bytes, fallback: datetime) -> datetime:
    match = re.search(rb'INTERNALDATE "([^"]+)"', metadata)
    if match:
        try:
            date = parsedate_to_datetime(match[1].decode().replace("-", " ", 2))
            return date if date.tzinfo else fallback
        except (ValueError, UnicodeError):
            pass
    return fallback
