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
import os
import subprocess
from pathlib import Path
import time
from threading import Lock
from .materials import publish
import ssl
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser


MAX_PAGE = 1_500_000
USER_AGENT = "KworkAgencySandbox/1.0"


DIRECTORY = ("https://api.gleif.org/api/v1/lei-records?filter%5Bfulltext%5D={query}"
             "&page%5Bnumber%5D=1&page%5Bsize%5D=25")


class ResearchError(RuntimeError):
    pass


@dataclass
class Row:
    values: list = field(default_factory=list)
    text: list | None = None
    heading: bool = False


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
        self.columns = {}
        self.header = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script","style"}:
            self.skip = True
            self.structured = [] if dict(attrs).get("type")=="application/ld+json" else None
        if tag=="table":
            self.header=[]
        if tag == "tr":
            self.open_rows.append(Row())
        if tag=="th" and self.open_rows:
            self.open_rows[-1].heading=True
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
                            fields = {k:str(v) for k,v in sorted(item.items()) if not k.startswith("@")
                                      and type(v) in (str,int,float) and 0<len(str(v))<300}
                            if 2<=len(fields)<=40:
                                self.columns[str(len(self.rows))]=list(fields)
                                self.rows.append(list(fields.values()))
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
            entry = self.open_rows.pop()
            row = entry.values
            if entry.heading:
                self.header=row
            elif self.header:
                self.columns[str(len(self.rows))]=self.header
            if 2 <= len(row) <= 40 and any(row):
                self.rows.append(row)


def parse_page(url,body):
    page=Document()
    if urlsplit(url).hostname!="api.gleif.org":
        page.feed(body.decode("utf8","replace"))
        return page
    try:
        response=json.loads(body)
        page.title="GLEIF LEI"
        for record in response["data"]:
            entity=record["attributes"]["entity"]
            address=entity["legalAddress"]
            values={"lei":record["id"],"name":entity["legalName"]["name"],"status":entity["status"],
                    "legaladdress":", ".join(address.get("addressLines") or []),
                    "city":address.get("city"),"country":address.get("country")}
            fields={k:v for k,v in values.items() if isinstance(v,str) and v.strip()}
            page.columns[str(len(page.rows))]=list(fields)
            page.rows.append(list(fields.values()))
        link=response.get("links",{}).get("next")
        if link and link.startswith("https://api.gleif.org/api/v1/lei-records?"):
            page.links.append((link,"next",None))
    except (KeyError,TypeError,ValueError,AttributeError) as exc:
        raise ResearchError("Invalid GLEIF response") from exc
    return page


def coverage(manifest,brief,target=None):
    records=manifest["organizations"]
    key="inn" if re.search(r"\bИНН\b",brief,re.I) else None
    candidates=sum(not row["conflicts"] and (key is None or row["key"]==key) for row in records)
    return dict(target=target,candidates=candidates,conflicts=sum(bool(r["conflicts"]) for r in records),
                unavailable=len(manifest["failures"]),incomplete=manifest["incomplete"],
                shortfall=max(0,target-candidates) if target else None)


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
        self.http_attempts = 0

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
        self.pace(host)
        if os.name == "nt":
            from .yandex_transport import ZONES, read
            if host.endswith(ZONES):
                limit = MAX_PAGE if parsed.path=="/robots.txt" else min(8<<20,getattr(self,"page_budget",MAX_PAGE))
                return read(url,self._address(host),limit)
            return self._external(url)
        return self._download(parsed)

    def pace(self, host):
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
        self.http_attempts += 1

    def _external(self, url):
        folder = Path(__file__).resolve().parents[1] / "work" / "research-fetcher"
        payload = json.dumps([url, getattr(self, "page_budget", MAX_PAGE),
                              getattr(self, "trace_network", False)]).encode()
        try:
            proc = subprocess.run(
                [str(folder / "research-fetcher.exe")], cwd=folder,
                env={"SystemRoot": os.environ["SystemRoot"]}, input=payload,
                capture_output=True, timeout=40, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW)
            header, body = proc.stdout.split(b"\n", 1)
            status, mime, trace = json.loads(header)
            if trace is not None:
                self.worker_trace = trace
            if status is None:
                raise ResearchError(mime)
            if len(body) > 8 << 20:
                raise ResearchError("Ответ загрузчика слишком большой")
            return status, mime, body
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ResearchError(f"Research fetcher: {type(exc).__name__}") from None

    @staticmethod
    def _address(host):
        try:
            addresses = socket.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ResearchError(f"DNS: {type(exc).__name__}") from None
        candidates = sorted({result[4][0] for result in addresses})
        if not candidates or any(not ipaddress.ip_address(ip).is_global for ip in candidates):
            raise ResearchError("Разрешены только публичные адреса источника")
        return candidates[0]

    def _download(self, parsed):
        try:
            connection = PinnedHTTPS(parsed.hostname, self._address(parsed.hostname))
            try:
                path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
                connection.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
                with connection.getresponse() as response:
                    # Large public manuals may use a separate bounded budget. Keep robots and batch defaults.
                    limit = MAX_PAGE if parsed.path == "/robots.txt" else min(8<<20,getattr(self,"page_budget",MAX_PAGE))
                    content = response.read(limit + 1)
                    if len(content) > limit or response.getheader("Content-Encoding", "identity") != "identity":
                        raise ResearchError("Ответ источника слишком большой или использует неподдерживаемое сжатие")
                    return response.status, response.getheader("Content-Type", ""), content
            finally:
                connection.close()
        except ssl.SSLCertVerificationError as exc:
            raise ResearchError(f"Источник недоступен (SSLCertVerificationError: {exc.verify_code}, {exc.verify_message})") from None
        except (OSError, http.client.HTTPException) as exc:
            raise ResearchError(f"Источник недоступен ({type(exc).__name__})") from None

    def check(self, url):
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
        return parsed

    def fetch(self, url):
        host = self.check(url).hostname
        status, content_type, body = self._request(url)
        mime = "json" if host=="api.gleif.org" else "html"
        if status!=200 or mime not in content_type.lower():
            raise ResearchError(f"Missing {mime} (HTTP {status})")
        page=parse_page(url,body)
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
            if seed==DIRECTORY:
                terms=[v.strip() for v in selectors if re.fullmatch(r"[^\W\d_][^\W\d_ -]*(?:[ -][^\W\d_]+){0,2}",v.strip()) and 3<=len(v.strip())<=48]
                for term in terms[:4]:
                    queue[seed.replace("{query}",quote_plus(term))]=10000
                continue
            seed = seed.replace("{query}",quote_plus(" ".join(sorted(words))[:180]))
            self._validate(seed)
            queue[seed] = 10000
        while queue and len(seen)<limit and size < (3_000_000 if DIRECTORY in seeds else 30_000_000):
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
                page=parse_page(url,raw)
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
            rows,columns=[],{}
            for i,row in enumerate(page.rows[:1000]):
                if all(len(c)<300 for c in row):
                    if str(i) in page.columns:
                        columns[str(len(rows))]=page.columns[str(i)]
                    rows.append(row)
            for row in rows:
                norm = tuple(c.casefold() for c in row)
                facts.setdefault(norm,dict(values=row,sources=[]))
                links = facts[norm]["sources"]
                if url not in links:
                    links.append(url)
            pages.append(dict(**meta,title=page.title[:240],source_dates=page.dates,
                              html_file=file.name,rows=rows,columns=columns,excerpt=" ".join(page.visible)[:2500]))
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
        entities = organizations(pages)
        register = [dict(key=k,identifier=v,evidence=claims,
                         conflicts=[name for name,choices in claims.items() if len(choices)>1])
                    for (k,v),claims in entities.items() if k==next(name for name in IDS if name in claims and any(
                        valid_id(name,value) for value in claims[name]))]
        data = json.dumps(dict(pages=pages,records=list(facts.values()),organizations=register,failures=failures,
            incomplete=bool(queue or failures or blocked)),ensure_ascii=False,separators=(",",":")).encode()
        if len(data)>3_900_000:
            raise ResearchError("Reduce source batch size; snapshots saved")
        result = directory/"research.json"
        publish(result,data)
        return result


ALIASES = {
    "инн": "inn", "taxid": "inn", "огрн": "ogrn", "registrationnumber": "ogrn",
    "название": "name", "наименование": "name", "организация": "name", "компания": "name",
    "названиекомпании": "name", "наименованиеорганизации": "name", "legalname": "name",
    "статус": "status", "адрес": "address", "телефон": "phone", "telephone": "phone",
    "сайт": "website", "почта": "email", "количествоисточников": "sourcecount",
}
IDS = ("inn","ogrn","lei","companynumber")


def field(label):
    key = re.sub(r"[\W_]", "", str(label).casefold())
    return ALIASES.get(key,key)


def canonical(key,value):
    from datetime import datetime
    if isinstance(value,datetime):
        value=value.date()
    text=" ".join(str(value).split())
    if key in ("inn","ogrn","phone","lei"):
        text=re.sub(r"[\s()-]", "",text)
        if key=="phone":
            text=re.sub(r"^(?:\+7|8)(?=\d{10}$)","7",text)
    if key=="website":
        return text.rstrip("/")
    return text.casefold()


def valid_id(key,value):
    if key=="inn":
        if not re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?",value) or len(set(value))==1:
            return False
        weights = ([2,4,10,3,5,9,4,6,8],) if len(value)==10 else (
            [7,2,4,10,3,5,9,4,6,8],[3,7,2,4,10,3,5,9,4,6,8])
        return all(sum(int(c)*w for c,w in zip(value,a))%11%10==int(value[len(a)]) for a in weights)
    if key=="ogrn":
        return bool(re.fullmatch(r"[1-9][0-9]{12}(?:[0-9]{2})?",value)) and int(value[:-1])%(len(value)-2)%10==int(value[-1])
    return bool(re.fullmatch(r"[a-z0-9]{20}" if key=="lei" else r"[a-z0-9-]{4,30}",value))


def source_rows(page):
    headers=page.get("headers",[])
    for i,row in enumerate(page["rows"]):
        if isinstance(row,dict):
            yield {field(k):v for k,v in row.items()}
            continue
        if any(field(v) in IDS for v in row) and len(row)>1:
            headers=row
            continue
        labels=page.get("columns",{}).get(str(i),headers)
        if labels and len(labels)==len(row) and len(set(map(field,labels)))==len(row):
            yield dict(zip(map(field,labels),row))


def organizations(pages):
    # Preserve disagreements. Only join records on a common stable, valid ID.
    from collections import defaultdict
    result=defaultdict(lambda:defaultdict(lambda:defaultdict(list)))
    for page in pages:
        for record in source_rows(page):
            for key in IDS:
                identity=canonical(key,record.get(key,""))
                if not valid_id(key,identity):
                    continue
                for k,v in record.items():
                    if v is not None and str(v).strip():
                        urls=result[(key,identity)][k][canonical(k,v)]
                        if page["url"] not in urls:
                            urls.append(page["url"])
    return result


def verify_sources(book,pages):
    """Verify each register field against cited evidence for the same entity."""
    index={p["url"]:p for p in pages}
    orgs=organizations(pages)
    groups={}
    seen=set()
    for sheet,rows in book.items():
        if len(rows)<2:
            return ["Empty sheet"]
        labels=list(map(field,rows[0]))
        identifier=next((k for k in IDS if k in labels),None)
        if not identifier and (orgs or set(labels)&{"name","address","status","phone","company"}):
            return ["Missing organization identifier"]
        for row in rows[1:]:
            if len(row)!=len(labels):
                return ["Invalid register shape"]
            values={}
            urls=set()
            count=None
            for k,v in zip(labels,row):
                if v in (None,""):
                    continue
                if re.match(r"^(?:источник|ссылка|source|url|proof|доказательство)",k) and k!="sourcecount":
                    if v not in index:
                        return ["Unknown citation"]
                    urls.add(v)
                elif k=="sourcecount":
                    count=v
                elif k.startswith(("неподтверждено","unverified")):
                    continue
                elif not k or k in values:
                    return ["Ambiguous register header"]
                else:
                    values[k]=canonical(k,v)
            if not identifier:
                # Unlabelled non-entity datasets retain strict source column order.
                signature=tuple(values.values())
                if len(signature)<2 or signature in seen or not urls:
                    return ["Duplicate or unsupported record"]
                seen.add(signature)
                for url in urls:
                    page=index[url]
                    if not any(tuple(canonical(k,v) for k,v in zip(values,r))==signature
                               and len(r)==len(signature) for r in page["rows"]):
                        return ["Source column mismatch"]
                if count is not None and count!=len(urls):
                    return ["Incorrect source count"]
                continue
            identity=(identifier,values.get(identifier,""))
            if identity not in orgs:
                return ["Invalid or unsourced organization ID"]
            group=groups.setdefault(identity,dict(fields={},urls=set(),sheets=set(),counts=[]))
            if sheet in group["sheets"] or any(k!=identifier and k in group["fields"] for k in values):
                return ["Duplicate organization"]
            group["fields"].update(values)
            group["urls"].update(urls)
            group["sheets"].add(sheet)
            if count is not None:
                group["counts"].append(count)
    for identity,group in groups.items():
        evidence=orgs[identity]
        urls=group["urls"]
        if not urls or len(group["fields"])<2 or any(v!=len(urls) for v in group["counts"]):
            return ["Missing citations or incorrect derived fields"]
        if any(len(choices)>1 for choices in evidence.values()):
            return ["Conflicting sources for organization"]
        if not urls.issubset(evidence[identity[0]][identity[1]]):
            return ["Source belongs to another organization"]
        for key,value in group["fields"].items():
            if not urls.intersection(evidence.get(key,{}).get(value,())):
                return ["Field not confirmed: "+key]
    return [] if groups or seen else ["No evidence rows"]
