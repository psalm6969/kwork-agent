"""Find public documents from approved entry pages and record provenance."""
from datetime import datetime, timezone
from dataclasses import dataclass, field
from collections import Counter
from hashlib import sha256
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser


MAX_PAGE = 1_500_000
USER_AGENT = "KworkAgencySandbox/1.0"


class ResearchError(RuntimeError):
    pass


@dataclass
class Row:
    values: list = field(default_factory=list)
    text: list | None = None


class Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.links = []
        self.open_rows = []
        self.link = None
        self.in_title = False
        self.title = ""
        self.dates = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.open_rows.append(Row())
        elif tag in {"td", "th"} and self.open_rows:
            self.open_rows[-1].text = []
        elif tag == "a" and (href := dict(attrs).get("href")):
            self.link = (href, [])
        elif tag == "title":
            self.in_title = True
        elif tag in {"meta", "time"}:
            fields = dict(attrs)
            label = fields.get("property", fields.get("name", "")).casefold()
            if tag == "time" or any(word in label for word in ("published", "modified", "updated", "date")):
                value = fields.get("datetime", fields.get("content", ""))
                if value and len(self.dates) < 12:
                    self.dates.append({"label": label or "time", "value": value[:120]})

    def handle_data(self, data):
        for row in self.open_rows:
            if row.text is not None:
                row.text.append(data)
        if self.link:
            self.link[1].append(data)
        if self.in_title:
            self.title += data

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag == "a" and self.link:
            href, name = self.link
            row = self.open_rows[-1].values if self.open_rows else None
            self.links.append((href, " ".join(" ".join(name).split()), row))
            self.link = None
        elif tag in {"td", "th"} and self.open_rows:
            row = self.open_rows[-1]
            if row.text is not None:
                row.values.append(" ".join(" ".join(row.text).split())[:300])
                row.text = None
        elif tag == "tr" and self.open_rows:
            row = self.open_rows.pop().values
            if 2 <= len(row) <= 40 and any(row):
                self.rows.append(row)


class PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address):
        super().__init__(host, timeout=10, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except OSError:
            raw.close()
            raise


class PublicResearch:
    def __init__(self, hosts):
        self.hosts = frozenset(hosts)
        self.robots = {}

    def _validate(self, url):
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if host in {"kwork.ru", "kwork.com"} or host.endswith((".kwork.ru", ".kwork.com")):
            raise ResearchError("Kwork не подключён как разрешённый программный источник")
        if (parsed.scheme != "https" or parsed.hostname not in self.hosts or parsed.port not in (443, None)
                or parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise ResearchError("Ссылка вне согласованного HTTPS-источника")
        return parsed

    def _request(self, url):
        parsed = self._validate(url)
        try:
            addresses = socket.getaddrinfo(parsed.hostname, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
            candidates = sorted({result[4][0] for result in addresses})
            if not candidates or any(not ipaddress.ip_address(ip).is_global for ip in candidates):
                raise ResearchError("Разрешены только публичные адреса источника")
            connection = PinnedHTTPS(parsed.hostname, candidates[0])
            try:
                path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
                connection.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
                with connection.getresponse() as response:
                    content = response.read(MAX_PAGE + 1)
                    if len(content) > MAX_PAGE or response.getheader("Content-Encoding", "identity") != "identity":
                        raise ResearchError("Ответ источника слишком большой или использует неподдерживаемое сжатие")
                    return response.status, response.getheader("Content-Type", ""), content
            finally:
                connection.close()
        except (OSError, http.client.HTTPException) as exc:
            raise ResearchError(f"Источник недоступен ({type(exc).__name__})") from None

    def fetch(self, url):
        parsed = self._validate(url)
        host = parsed.hostname
        if host not in self.robots:
            status, _, body = self._request(f"https://{host}/robots.txt")
            if status not in (200, 404):
                raise ResearchError(f"Недоступны правила источника (HTTP {status})")
            rules = RobotFileParser()
            rules.parse(body.decode("utf-8", errors="replace").splitlines() if status == 200 else [])
            self.robots[host] = rules
        if not self.robots[host].can_fetch(USER_AGENT, url):
            raise ResearchError("Путь закрыт правилами robots.txt")
        status, content_type, body = self._request(url)
        if status != 200 or "html" not in content_type.lower():
            raise ResearchError(f"HTML не получен (HTTP {status})")
        page = Document()
        page.feed(body.decode("utf-8", errors="replace"))
        return page, sha256(body).hexdigest(), body

    def collect(self, seeds, selectors, directory, *, require_follow=True):
        """Follow at most two relevant links under the same approved host scope."""
        words = {word.casefold() for term in selectors for word in re.findall(r"[\w-]{3,}", term)}
        years = {word for word in words if re.fullmatch(r"(?:19|20)\d\d", word)}
        if not words:
            raise ResearchError("В плане нет признаков искомого источника")
        seen, pages, candidates = set(), [], {}

        def register(url):
            page, checksum, body = self.fetch(url)
            seen.add(url)
            name = f"source-{len(pages) + 1}.html"
            (directory / name).write_bytes(body)
            rows = page.rows
            if years and (matching := [row for row in rows if row[0] in years]):
                rows = [row for row in rows if "jan" in {cell.lower() for cell in row}][:1] + matching
            pages.append({"url": url, "title": page.title.strip()[:240], "html_file": name, "sha256": checksum,
                          "retrieved_at": datetime.now(timezone.utc).isoformat(), "source_dates": page.dates, "rows": rows[:45]})
            return page

        directory.mkdir(parents=True, exist_ok=True)
        for seed in seeds[:2]:
            page = register(seed)
            for href, text, row in page.links:
                url = urljoin(seed, href)
                try:
                    self._validate(url)
                except ValueError:
                    continue
                except ResearchError:
                    continue
                if url in seen or not row or not re.search(r"\.html?$|\.ashx$", urlsplit(url).path, re.I):
                    continue
                tokens = set(re.findall(r"[\w-]+", f"{text} {' '.join(row)} {urlsplit(url).path}".casefold()))
                matches = tokens & words
                if matches:
                    label = row[0].strip().casefold()
                    candidates[url] = (matches, label)
        frequency = Counter(term for matches, _ in candidates.values() for term in matches)

        def relevance(url):
            matches, label = candidates[url]
            exact_label = 3 if label in words else 0
            return exact_label + sum(1 / frequency[term] for term in matches)

        failures = []
        for candidate in sorted(candidates, key=lambda url: (-relevance(url), url))[:2]:
            try:
                register(candidate)
            except ResearchError as exc:
                failures.append({"url": candidate, "reason": str(exc)})
        manifest = directory / "research.json"
        manifest.write_text(json.dumps({"pages": pages, "failures": failures}, ensure_ascii=False, indent=2), encoding="utf-8")
        if require_follow and len(pages) <= len(seeds):
            raise ResearchError("Не удалось найти доступный документ по плану поиска")
        return manifest
