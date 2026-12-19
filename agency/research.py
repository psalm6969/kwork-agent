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
import time
from threading import Lock
from .materials import publish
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
        self.visible = []
        self.skip = False
        self.structured = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script","style"}:
            self.skip = True
            self.structured = [] if dict(attrs).get("type")=="application/ld+json" else None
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
        if self.skip:
            if self.structured is not None:
                self.structured.append(data)
            return
        if data.strip() and len(self.visible)<600:
            self.visible.append(data.strip()[:300])
        for row in self.open_rows:
            if row.text is not None:
                row.text.append(data)
        if self.link:
            self.link[1].append(data)
        if self.in_title:
            self.title += data

    def handle_endtag(self, tag):
        if tag in {"style","script"}:
            self.skip = False
            if self.structured:
                try:
                    records = json.loads("".join(self.structured))
                except (ValueError,RecursionError):
                    records = []
                if isinstance(records,dict):
                    records = records.get("@graph",[records])
                if isinstance(records,list):
                    for item in records[:1000]:
                        if isinstance(item,dict) and item.get("name"):
                            fields = [str(v) for k,v in sorted(item.items()) if not k.startswith("@")
                                      and type(v) in (str,int,float) and 0<len(str(v))<=300]
                            if 2<=len(fields)<=40:
                                self.rows.append(fields)
            self.structured = None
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


_schedule = {}
_schedule_lock = Lock()


class PublicResearch:
    def __init__(self, hosts):
        self.hosts = frozenset(hosts)
        self.robots = {}

    def _validate(self, url):
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]",host) or len(url)>2048 or re.search(r"[\x00-\x20\\]",url):
            raise ResearchError("Invalid public URL")
        if host in {"kwork.ru", "kwork.com"} or host.endswith((".kwork.ru", ".kwork.com")):
            raise ResearchError("Kwork не подключён как разрешённый программный источник")
        if (parsed.scheme != "https" or parsed.hostname not in self.hosts or parsed.port not in (443, None)
                or parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise ResearchError("Ссылка вне согласованного HTTPS-источника")
        return parsed

    def _request(self, url):
        parsed = self._validate(url)
        host = parsed.hostname
        if getattr(self,"stopped",lambda:False)():
            raise ResearchError("Research paused")
        rules = self.robots.get(host)
        delay = max(1, rules.crawl_delay(USER_AGENT) or 0) if rules else 1
        if rules and (rate := rules.request_rate(USER_AGENT)):
            delay = max(delay,rate.seconds/max(1,rate.requests))
        if delay>60:
            raise ResearchError("Source cadence exceeds job budget")
        with _schedule_lock:
            start = max(time.monotonic(),_schedule.get(host,0)+delay)
            _schedule[host] = start
        time.sleep(max(0,start-time.monotonic()))
        if getattr(self,"stopped",lambda:False)():
            raise ResearchError("Research paused")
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
            publish(directory / name,body)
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

    def batch(self, seeds, selectors, directory, *, limit=40, stopped=lambda: False):
        """Replay pinned snapshots, then expand relevant links from approved entry points."""
        self.stopped = stopped
        from urllib.parse import urldefrag
        if not 1 <= len(seeds) <= 16 or not 1 <= limit <= 256:
            raise ResearchError("Invalid crawl bounds")
        directory.mkdir(parents=True,exist_ok=True)
        words = set(re.findall(r"[\w-]{3,}", " ".join(selectors).casefold()))
        if not words:
            raise ResearchError("Missing search terms")
        queue, seen, blocked = {}, set(), set()
        pages, failures, facts = [], [], {}
        size = 0
        from urllib.parse import quote_plus
        for seed in seeds:
            seed = seed.replace("{query}",quote_plus(" ".join(sorted(words))[:180]))
            self._validate(seed)
            queue[seed] = 10000
        while queue and len(seen)<limit and size < 30_000_000:
            if stopped():
                raise ResearchError("Research paused")
            url = max(queue,key=queue.get)
            del queue[url]
            seen.add(url)
            host = self._validate(url).hostname
            if host in blocked:
                continue
            key = sha256(url.encode()).hexdigest()
            file = directory / (key+".html")
            checkpoint = file.with_suffix(".json")
            if any(p.resolve()!=p.absolute() for p in (file,checkpoint)):
                raise ResearchError("Invalid snapshot path")
            if checkpoint.exists():
                meta = json.loads(checkpoint.read_bytes())
                if file.stat().st_size>MAX_PAGE:
                    raise ResearchError("Oversized snapshot")
                raw = file.read_bytes()
                if meta["url"]!=url or sha256(raw).hexdigest()!=meta["sha256"]:
                    raise ResearchError("Snapshot mismatch")
                page = Document()
                page.feed(raw.decode("utf8","replace"))
            else:
                try:
                    page, checksum, raw = self.fetch(url)
                except ResearchError as exc:
                    if stopped():
                        raise
                    failures.append(dict(url=url,reason=str(exc)))
                    if re.search(r"HTTP (401|403|429)|правила источника",str(exc)):
                        blocked.add(host)
                    continue
                meta = dict(url=url,sha256=checksum,retrieved_at=datetime.now(timezone.utc).isoformat())
                publish(file,raw)
                publish(checkpoint,json.dumps(meta).encode())
            size += len(raw)
            rows = [row for row in page.rows[:1000] if not any(len(c)>=300 for c in row)]
            for row in rows:
                norm = tuple(c.casefold() for c in row)
                facts.setdefault(norm,dict(values=row,sources=[]))
                links = facts[norm]["sources"]
                if url not in links:
                    links.append(url)
            pages.append(dict(**meta,title=page.title[:240],source_dates=page.dates,
                              html_file=file.name,rows=rows,excerpt=" ".join(page.visible)[:2500]))
            for href,label,row in page.links[:2000]:
                try:
                    link = urldefrag(urljoin(url,href)).url
                    path = self._validate(link).path
                except (ValueError,ResearchError):
                    continue
                if link in seen or len(queue)>=4096:
                    continue
                haystack = " ".join([path,label,*(row or [])]).casefold()
                score = sum(w in haystack for w in words)
                if score or re.fullmatch(r"(?i)next|далее|следующая|[0-9]+|[›»→]",label):
                    queue[link]=max(queue.get(link,0),score+1)
        if stopped():
            raise ResearchError("Research paused")
        if not pages:
            raise ResearchError("No permitted sources responded")
        for fact in facts.values():
            fact["distinct_hosts"] = len({urlsplit(link).hostname for link in fact["sources"]})
        data = json.dumps(dict(pages=pages,records=list(facts.values()),failures=failures,
            incomplete=bool(queue or failures or blocked)),ensure_ascii=False,separators=(",",":")).encode()
        if len(data)>3_900_000:
            raise ResearchError("Reduce source batch size; snapshots saved")
        result = directory/"research.json"
        publish(result,data)
        return result


def verify_sources(book, pages):
    """Factual registers only. Match literal fields within one cited record, never across entities."""
    import datetime as dt
    def canonical(cell):
        if isinstance(cell,dt.datetime):
            cell = cell.date()
        return " ".join(str(cell).casefold().split())
    index = {p["url"]: [set(map(canonical,row)) for row in p["rows"]] for p in pages}
    seen = set()
    for rows in book.values():
        for row in rows[1:]:
            urls = [v for v in row if isinstance(v,str) and v in index]
            values = tuple(canonical(v) for v in row if v not in urls and v is not None and v!="")
            if len(set(values))<2 or not urls or values in seen:
                return ["Duplicate, insufficient data or missing citation"]
            seen.add(values)
            if not all(any(set(values)<=record for record in index[url]) for url in urls):
                return ["Fields not confirmed together by the cited source"]
    return [] if seen else ["No evidence rows"]
