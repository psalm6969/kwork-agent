"""App Server dynamic tools scoped to a single ephemeral rootless container."""
import asyncio
import base64
import json
from urllib.parse import urlsplit, urljoin, urldefrag
import re

from . import web_qa
from .codex import CodexError, CodexLimitError, object_schema
from .discovery import bound_quote, discover, extract
from .project_container import ContainerProject, IMAGE
from .project_runtime import validate, ExportError
from .privacy import has_credentials
from .research import PublicResearch, ResearchError
from .wasm import GuestError

TEXT = {"type":"string"}
# Only regular files are exported. Dependencies installed locally are not deliverables.
EXPORT = """
import os, pathlib, json, base64, hashlib
def fail(code,path):
    print(hashlib.sha256(os.fsencode(path)).hexdigest()[:16])
    raise SystemExit(code)
tree = {}
total = 0
for root,dirs,names in os.walk('.'):
    for d in dirs:
        if (pathlib.Path(root)/d).is_symlink():
            fail(40,pathlib.Path(root)/d)
    dirs[:] = [d for d in dirs if d not in ('node_modules','__pycache__','.pytest_cache','.git','.venv')]
    for n in names:
        p=pathlib.Path(root)/n
        if p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1:
            fail(40,p)
        total += p.stat().st_size
        if total > 16*1024*1024:
            fail(41,p)
        if len(tree)>=1024:
            fail(42,p)
        try:
            tree[str(p)]=base64.b64encode(p.read_bytes()).decode() if n.endswith(('.png','.jpeg','.jpg')) else p.read_bytes().decode('utf8')
        except UnicodeError:
            fail(43,p)
print(json.dumps(tree,ensure_ascii=False))
"""


def tool(name, description, args):
    return dict(type="function", name=name, description=description, inputSchema=object_schema(args),deferLoading=False)


class Toolbox:
    def __init__(self, runtime, tree, guard, model, skills, public=False, topic=None, *, archive=None):
        self.runtime, self.tree, self.guard, self.model = runtime, tree, guard, model
        self.skills = skills
        self.public = public and archive is not None
        self.fixed_query = None if public else topic
        self.proc = None
        self.calls = 0
        self.tool_bytes = 0
        self.checkpoint = None
        self.drafts = None
        self.reader = PublicResearch(set())
        self.reader.page_budget = 8<<20
        self.hits, self.evidence = {}, {}
        self.pages, self.queries = {}, {}
        self.passages = {}
        self.search_count = 0
        self.stalled = 0
        self.failed_batches = 0
        self.browser = None
        self.archive = archive
        if archive:
            for key, hits in archive.searches().items():
                self.hits.update({row["url"]:row for row in hits})
                self.queries[key] = json.dumps(hits[:16],ensure_ascii=False)
            self.reader.hosts = frozenset(urlsplit(u).hostname for u in self.hits)
        self.specs = [
            tool("terminal","Run POSIX shell in persistent /work. Inspect or edit files, build and test. "
                 "No network. Use head, tail or sed for long output. Keep deliverables only.",{"command":TEXT}),
            tool("preview","View isolated project at three widths. Requires index.html and README.md.",{}),
            tool("skill","Load one approved guide: "+", ".join(skills),{"name":TEXT})]
        if public or topic:
            self.specs += [
                tool("find","Read short passages around a keyword in up to 8 search URLs. Use page for more.",{
                    "urls":{"type":"array","items":TEXT},"term":TEXT}),
                tool("page","Read a public HTTPS URL. Pass exact public quote to record evidence, empty to inspect. "
                     "The first page also lists same-host links for further verification.",
                     {"url":TEXT,"quote":TEXT,"offset":{"type":"integer"}})]
            if self.public:
                self.specs += [
                    tool("search","If native Web Search is unavailable, batch up to 8 distinct public queries "
                         "in one Codex CLI search. Use recall first. No customer data or secrets.",
                         {"queries":{"type":"array","items":TEXT,"minItems":1,"maxItems":8}}),
                    tool("recall","List up to 12 cached public URLs matching a term in the URL or search query. "
                         "Empty term lists recent sources. Use built-in Web Search for new queries.",{"term":TEXT}),
                    tool("browser","Read public pages with JS. open: HTTPS URL. dom, click, wait, fill, select: CSS selector. "
                         "Use value for fill (public search text) or select (option label), otherwise empty. "
                         "screenshot: empty target. Only approved public queries, no logins or writes. "
                         "Use page with an archived document URL to verify evidence.",{"action":TEXT,"target":TEXT,"value":TEXT})]
            elif topic:
                self.specs.append(tool("search","Search only the cleared suggested_topic.",{"query":TEXT}))

    def web_search(self, item):
        self.guard()
        action = item.get("action") or {}
        query = " ".join((item.get("query") or action.get("url") or "").casefold().split())
        if not query or len(query)>2048 or has_credentials(query) or "@" in query:
            raise CodexError("Invalid public search")
        self.search_count += 1
        hits = []
        for hit in (item.get("results") or [])[:12]:
            if isinstance(hit, dict) and isinstance(hit.get("url"),str):
                url = hit["url"]
                if url.startswith("https://") and len(url)<=2048 and not has_credentials(url):
                    hits.append({"url":url,"excerpt":str(hit.get("title",""))[:80]})
        if action.get("url") and action["url"].startswith("https://") and not has_credentials(action["url"]):
            hits.append({"url":action["url"],"excerpt":""})
        self.hits.update({row["url"]:row for row in hits})
        if hits:
            self.queries[query] = json.dumps(hits,ensure_ascii=False)
            self.archive.remember(query,hits)
        self.stalled += 1
        if self.stalled >= 12:
            raise CodexError("No new checked sources across consecutive searches")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self.browser:
            await self.browser.close()
            self.browser = None
        if self.proc is None:
            return
        if self.proc.returncode is None:
            cleanup = await asyncio.create_subprocess_exec(*self.cli,"rm","-f",self.name,env=self.env,
                stdout=-3, stderr=-3)
            try:
                await asyncio.wait_for(cleanup.wait(),10)
            except TimeoutError:
                cleanup.kill()
                await cleanup.wait()
        self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(),3)
        except TimeoutError:
            self.proc.kill()
            await self.proc.wait()
        for _ in range(15):
            check = await asyncio.create_subprocess_exec(*self.cli,"ps","-aq","--filter","name="+self.name,
                stdout=-1,stderr=-3,env=self.env)
            output,_ = await asyncio.wait_for(check.communicate(),5)
            if check.returncode == 0 and not output.strip():
                return
            await asyncio.sleep(.2)
        raise GuestError("Container removal unconfirmed")

    async def reset(self,tree):
        await self.__aexit__()
        self.proc = None
        self.tree = tree

    def check_runtime(self):
        if type(self.runtime) is not ContainerProject or not self.runtime.wsl or self.runtime.image != IMAGE:
            raise GuestError("Pinned WSL Docker required")

    async def start(self):
        self.check_runtime()
        self.guard()
        if self.proc is not None:
            return
        self.cli,args,self.env,self.name = await asyncio.to_thread(self.runtime.command)
        self.guard()
        self.proc = await asyncio.create_subprocess_exec(*args,env=self.env,stdin=-1,stdout=-1,stderr=-3)
        # Lifetime is tied to the supervisor pipe, even if the supervisor crashes.
        boot = ["python","-I","-S","-c","import sys;print('ready',flush=True);sys.stdin.read()"]
        self.proc.stdin.write((json.dumps([validate(self.tree) if self.tree else {},boot,None])+"\n").encode())
        await self.proc.stdin.drain()
        if (await asyncio.wait_for(self.proc.stdout.readline(),25)).strip()!=b"ready":
            raise GuestError("Workspace did not start")

    async def execute(self, argv, limit):
        await self.start()
        proc = await asyncio.create_subprocess_exec(*self.cli,"exec","--user","65534:65534",
            "--workdir","/work",self.name,"env","-i","HOME=/tmp","PATH=/usr/local/bin:/usr/bin:/bin",
            "PIP_NO_INDEX=1","PYTHONDONTWRITEBYTECODE=1","npm_config_offline=true",
            "npm_config_ignore_scripts=true",*argv,env=self.env,stdin=-3,stdout=-1,stderr=-2)
        buf = bytearray()
        try:
            async with asyncio.timeout(45):
                while chunk := await proc.stdout.read(32768):
                    self.guard()
                    if len(buf)+len(chunk)>limit:
                        raise GuestError("Output exceeds safe limit")
                    buf.extend(chunk)
                return await proc.wait(),buf.decode("utf8","replace")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
                # A detached docker exec may outlive the client. Drop the entire guest.
                await self.__aexit__()
                self.proc = None

    async def snapshot(self):
        if not self.proc:
            return self.tree
        code, raw = await self.execute(["python","-I","-S","-c",EXPORT],24<<20)
        if code:
            rule={40:"link",41:"size",42:"count",43:"encoding"}.get(code)
            if rule and len(raw.strip())==16 and all(c in "0123456789abcdef" for c in raw.strip()):
                error=GuestError if code==40 else ExportError
                raise error(f"Export rule={rule} id={raw.strip()}. Keep regular UTF-8 files and valid images only. Move scratch data to /tmp")
            raise GuestError("Unconfirmed workspace export")
        tree = json.loads(raw)
        if not isinstance(tree,dict) or not all(isinstance(t,str) for t in tree.values()):
            raise GuestError("Invalid workspace snapshot")
        self.tree = validate(tree) if tree else {}
        return self.tree

    async def invoke(self, name, args):
        self.guard()
        if name not in {t["name"] for t in self.specs}:
            raise GuestError("Tool unavailable")
        if name == "terminal":
            code, text = await self.execute(["sh","-c",args["command"]],1<<20)
            if self.checkpoint and self.drafts:
                try:
                    tree = await self.snapshot()
                except GuestError as exc:
                    raise GuestError(f"{exc}. Workspace not saved. Inspect and correct the file in /work before finishing.") from None
                self.guard()
                if tree:
                    self.drafts.save_workspace(self.checkpoint,tree)
            budget = min(48000,12000+len(self.tree)*256)
            if len(text)>budget:
                text = text[:budget//2]+"\n[truncated; page with sed]\n"+text[-budget//2:]
            return f"exit={code}\n{text}"
        if name == "skill":
            if args["name"] not in self.skills:
                raise GuestError("Unknown guide")
            return (self.model.skills_root/args["name"]/"SKILL.md").read_text(encoding="utf8")[:24000]
        if name == "preview":
            checks = [{"criterion":"screen","steps":[{"action":"visible","selector":"body","value":""}]}]
            return await web_qa.inspect(self.runtime,await self.snapshot(),checks,self.guard)
        if name == "recall":
            term = args["term"].casefold()
            urls = dict.fromkeys(u for u in reversed(self.archive.saved_urls()) if term in u.casefold())
            for query, data in reversed(self.queries.items()):
                for row in json.loads(data):
                    if term in query or term in row["url"].casefold():
                        urls.setdefault(row["url"],None)
            return json.dumps(list(urls)[:12],ensure_ascii=False)
        if name == "browser":
            from .research_browser import Browser
            if not self.browser:
                self.browser = Browser(self)
            return await self.browser.inspect(args["action"],args["target"],args.get("value",""))
        if name == "search":
            queries = args["queries"] if self.public else [args["query"]]
            if not isinstance(queries,list) or not 1<=len(queries)<=8 or any(
                    not isinstance(q,str) or not q.strip() or len(q)>400 or has_credentials(q)
                    or re.search(r"@|\b(?:\d[ -]?){12,}\b",q) for q in queries):
                raise GuestError("Use short, non-sensitive public queries")
            if not self.public and queries != [self.fixed_query]:
                raise GuestError("Private project: only the cleared suggested_topic is allowed")
            key = "\n".join(dict.fromkeys(" ".join(q.casefold().split()) for q in queries))
            if key in self.queries:
                return self.queries[key]
            if self.failed_batches >= 2:
                raise GuestError("No new verified pages. Inspect saved hits or report the shortfall.")
            self.failed_batches += 1
            data = await discover(self.model,key.splitlines())
            new = [r for r in data["sources"] if r["url"] not in self.hits]
            self.hits.update({r["url"]:r for r in data["sources"]})
            self.reader.hosts = frozenset(urlsplit(url).hostname for url in self.hits)
            compact = [{"url":r["url"],"excerpt":r["snippet"][:100]} for r in (new or data["sources"])[:12]]
            result = json.dumps(compact,ensure_ascii=False)
            self.queries[key] = result
            if self.archive:
                self.archive.remember(key,compact)
            return result
        if name == "find":
            async def find(url):
                try:
                    await self.invoke("page",dict(url=url,offset=0,quote=""))
                    text,_ = self.pages[url]
                    positions = [m.start() for m in re.finditer(re.escape(args["term"][:80]),text,re.I)][:3]
                    clips = []
                    for i in positions:
                        start = max(0,i-200)
                        # Preserve adjacency without inventing a sentence boundary on truncation.
                        clips.append(("…" if start else "") + text[start:i+400] +
                                     ("…" if i+400 < len(text) else ""))
                    clips = clips or [text[:600]]
                    if len(self.passages) >= 64:
                        self.passages.pop(next(iter(self.passages)))
                    self.passages[url] = (clips, self.pages[url][1])
                    return clips
                except (ResearchError, GuestError, OSError, KeyError, ValueError):
                    return "Unavailable. Select alternative."
            urls = list(dict.fromkeys(args["urls"][:8]))
            return json.dumps(dict(zip(urls,await asyncio.gather(*(find(u) for u in urls)))),ensure_ascii=False)
        url = args["url"]
        if self.public:
            if has_credentials(url):
                raise GuestError("Credentials in source URL")
            self.reader.hosts |= {urlsplit(url).hostname}
            self.reader._validate(url)
        elif url not in self.hits:
            raise GuestError("Use a search result URL")
        if url not in self.pages:
            saved = self.archive.read(url) if self.archive else None
            if not saved:
                parsed,digest,raw = await asyncio.to_thread(self.reader.fetch,url)
                self.guard()
                if self.archive:
                    links = {}
                    for href,label,_ in parsed.links:
                        try:
                            link = urldefrag(urljoin(url,href)).url
                            if link==url or self.reader._validate(link).hostname!=urlsplit(url).hostname:
                                continue
                            links[link] = label[:80]
                        except (ResearchError,ValueError):
                            continue
                        if len(links)>=40:
                            break
                    self.archive.remember("links:"+url,[{"url":u,"excerpt":v} for u,v in links.items()])
                    self.hits.update({u:{"url":u} for u in links})
                saved = (await asyncio.to_thread(self.archive.save,url,raw) if self.archive else
                         (await asyncio.to_thread(extract,raw,blocks=True),digest))
                self.stalled = 0
                self.failed_batches = 0
                self.hits[url] = {"url":url}
            text,digest = saved
            while self.pages and sum(len(p[0]) for p in self.pages.values())+len(text)>12_000_000:
                del self.pages[next(iter(self.pages))]
            self.pages[url] = text,digest
        text,digest = self.pages[url]
        off = max(0,int(args["offset"]))
        quote = args["quote"].strip()
        match = 16 <= len(quote)<=2000 and quote in text
        if match:
            self.evidence[url] = {"quote":quote,"sha256":digest}
            return "Verified exact quote."
        if quote:
            pos = text.casefold().find(quote[:32].casefold())
            if pos >= 0:
                off = max(0,pos-120)
        result = dict(verified=False,text=text[off:off+1300],offset=off,length=len(text))
        if self.archive and off==0:
            result["links"] = self.archive.links(url)[:16]
        return json.dumps(result,ensure_ascii=False)

    def confirmed(self, rows):
        """Only literal, entity-bound claims. Do not silently accept richer paraphrases."""
        kept,seen = [],set()
        for row in rows:
            name,fact,url = (row[k].strip() for k in ("name","fact","url"))
            key = re.sub(r"\W+","",name.casefold())
            if len(key)<5 or key in seen or not 16<=len(fact)<=600:
                continue
            page = self.pages.get(url)
            if not page and getattr(self,"archive",None):
                page = self.archive.read(url)
            if page:
                text,digest = page
                quote = bound_quote(text,name,fact)
            else:
                clips,digest = getattr(self,"passages",{}).get(url,([],None))
                quote = next((q for clip in clips if (q := bound_quote(clip,name,fact))),None)
            if not quote:
                continue
            seen.add(key)
            kept.append(dict(name=name,fact=fact,url=url,sha256=digest))
            evidence = self.evidence.get(url)
            if evidence and evidence["sha256"] == digest:
                quote = "\n\n".join(dict.fromkeys([*evidence["quote"].split("\n\n"),quote]))
            self.evidence[url] = dict(quote=quote,sha256=digest)
        return kept

    async def call(self, name, args):
        self.check_runtime()
        self.calls += 1
        try:
            result = await self.invoke(name,args)
            if isinstance(result,list):
                items = [dict(type="inputImage",imageUrl="data:image/png;base64,"+base64.b64encode(img).decode()) for img in result]
            else:
                items = [dict(type="inputText",text=result)]
            self.tool_bytes += sum(len(item.get("text","").encode()) for item in items)
            return dict(success=True,contentItems=items)
        except CodexLimitError:
            raise
        except (CodexError, GuestError, ResearchError, OSError, ValueError, KeyError, TypeError) as exc:
            self.guard()
            return dict(success=False,contentItems=[dict(type="inputText",text=json.dumps(
                dict(error=type(exc).__name__,detail=str(exc)[:400]),ensure_ascii=False))])
