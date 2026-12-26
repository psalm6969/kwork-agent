"""App Server dynamic tools scoped to a single ephemeral rootless container."""
import asyncio
import base64
import json
from urllib.parse import urlsplit

from . import web_qa
from .codex import CodexError, CodexLimitError, object_schema
from .discovery import discover, extract
from .project_container import ContainerProject, IMAGE
from .project_runtime import validate
from .research import PublicResearch, ResearchError
from .wasm import GuestError

TEXT = {"type":"string"}
# Only regular files are exported. Dependencies installed locally are not deliverables.
EXPORT = """
import os, pathlib, json, base64
tree = {}
total = 0
for root,dirs,names in os.walk('.'):
    dirs[:] = [d for d in dirs if d not in ('node_modules','__pycache__','.pytest_cache','.git','.venv')]
    for n in names:
        p=pathlib.Path(root)/n
        if p.is_symlink() or not p.is_file():
            raise ValueError('regular files only')
        total += p.stat().st_size
        if total > 16*1024*1024 or len(tree)>=1024:
            raise ValueError('snapshot size')
        tree[str(p)]=base64.b64encode(p.read_bytes()).decode() if n.endswith(('.png','.jpeg','.jpg')) else p.read_text(encoding='utf8')
print(json.dumps(tree,ensure_ascii=False))
"""


def tool(name, description, args):
    return dict(type="function", name=name, description=description, inputSchema=object_schema(args),deferLoading=False)


class Toolbox:
    def __init__(self, runtime, tree, guard, model, skills, public=False, topic=None):
        self.runtime, self.tree, self.guard, self.model = runtime, tree, guard, model
        self.skills = skills
        self.fixed_query = None if public else topic
        self.proc = None
        self.calls = 0
        self.reader = PublicResearch(set())
        self.reader.page_budget = 8<<20
        self.hits, self.evidence = {}, {}
        self.specs = [
            tool("terminal","Run POSIX shell in persistent /work. Inspect or edit files, build and test. "
                 "No network. Use head, tail or sed for long output. Keep deliverables only.",{"command":TEXT}),
            tool("preview","View isolated project at three widths. Requires index.html and README.md.",{}),
            tool("skill","Load one approved guide: "+", ".join(skills),{"name":TEXT})]
        if public or topic:
            self.specs += [
                tool("search","Live public Web Search. Reformulate on errors. Never include private data.",{"query":TEXT}),
                tool("page","Read a discovered URL. Pass exact public quote to record evidence, empty to inspect.",
                     {"url":TEXT,"quote":TEXT,"offset":{"type":"integer"}})]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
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
            raise GuestError("Remove unsupported or oversized generated files before export")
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
        if name == "search":
            if self.fixed_query and args["query"] != self.fixed_query:
                raise GuestError("Private project: only the cleared suggested_topic is allowed")
            data = await discover(self.model,args["query"])
            self.hits.update({r["url"]:r for r in data["sources"]})
            self.reader.hosts = frozenset(urlsplit(url).hostname for url in self.hits)
            return json.dumps(data,ensure_ascii=False)[:48000]
        url = args["url"]
        if url not in self.hits:
            raise GuestError("Use a search result URL")
        _,digest,raw = await asyncio.to_thread(self.reader.fetch,url)
        text = extract(raw)
        off = max(0,int(args["offset"]))
        quote = " ".join(args["quote"].split())
        match = 16 <= len(quote)<=2000 and quote in text
        if match:
            self.evidence[url] = {"quote":quote,"sha256":digest}
        return json.dumps(dict(verified=match,text=text[off:off+12000],length=len(text)),ensure_ascii=False)

    async def call(self, name, args):
        self.check_runtime()
        self.calls += 1
        try:
            result = await self.invoke(name,args)
            if isinstance(result,list):
                items = [dict(type="inputImage",imageUrl="data:image/png;base64,"+base64.b64encode(img).decode()) for img in result]
            else:
                items = [dict(type="inputText",text=result)]
            return dict(success=True,contentItems=items)
        except CodexLimitError:
            raise
        except (CodexError, GuestError, ResearchError, OSError, ValueError, KeyError, TypeError) as exc:
            self.guard()
            return dict(success=False,contentItems=[dict(type="inputText",text=str(exc)[:400])])
