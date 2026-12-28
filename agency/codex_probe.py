"""Read-only App Server RPCs. Do not log the raw account object, stderr or RPC payload."""
import asyncio
import json
import time

from .codex import CodexError, command, environment, official_limit


def classify(text):
    text = text.casefold()
    if "unable to open database file" in text or "failed to initialize sqlite" in text:
        return "sqlite_open"
    if "database is locked" in text:
        return "sqlite_locked"
    if "unauthorized" in text or "401" in text or "authentication required" in text:
        return "auth_error"
    if any(s in text for s in ("error sending request", "network", "connection reset", "tls", "dns")):
        return "network_error"
    if "os error 5" in text or "permission denied" in text:
        return "access_denied"
    return "unavailable"


def limits(bucket):
    credits = bucket.get("credits") or {}
    windows = {name:{"used_percent":item["usedPercent"],"resets_at":item.get("resetsAt")}
               for name in ("primary","secondary")
               if isinstance(item:=bucket.get(name),dict)
               and type(item.get("usedPercent")) in (int,float) and 0<=item["usedPercent"]<=100}
    data = {"subscription_only": credits.get("hasCredits") is False and credits.get("unlimited") is False,
            "quota":windows, "limit_reached":bucket.get("rateLimitReachedType") is not None}
    data["status"] = ("exhausted" if official_limit(data)[0] else
                      "unavailable" if not windows else "available" if data["subscription_only"] else
                      "subscription_unverified")
    return data


class ProbeError(CodexError):
    def __init__(self, kind, method, code=None):
        self.kind = kind
        self.code = code
        super().__init__(f"{method}: {kind}" + (f" ({code})" if type(code) is int else ""))


class Probe:
    def __init__(self, model):
        self.model = model
        self.process = self.stderr = None
        self.seq = 0
        self.failure = None

    async def drain(self):
        while block := await self.process.stderr.read(4096):
            reason = classify(block.decode("utf8","replace"))
            if reason != "unavailable" and self.failure not in ("sqlite_open","sqlite_locked"):
                self.failure = reason

    async def start(self):
        start = time.monotonic()
        try:
            self.process = await asyncio.create_subprocess_exec(
                *command(),"app-server","--stdio",env=environment(),stdin=-1,stdout=-1,stderr=-1,limit=4<<20)
        except OSError as exc:
            raise ProbeError("startup_error","launch",exc.errno) from None
        self.stderr = asyncio.create_task(self.drain())
        self.log("launch",start)
        await self.rpc("initialize",{"clientInfo":{"name":"kwork-agency","version":"0.1.0"}})
        await self.rpc("initialized",notify=True)

    def log(self, method, start, status="ok", code=None):
        row = dict(method=method,ms=round((time.monotonic()-start)*1000),status=status,
                   pid=self.process.pid if self.process else None,code=code)
        self.model.diagnostics.append(row)
        del self.model.diagnostics[:-64]

    async def rpc(self, method, params=None, notify=False):
        self.seq += 1
        message = {"method":method}
        if params is not None:
            message["params"] = params
        if not notify:
            message["id"] = self.seq
        start = time.monotonic()
        try:
            async with asyncio.timeout(14):
                self.process.stdin.write((json.dumps(message)+"\n").encode())
                await self.process.stdin.drain()
                if notify:
                    return {}
                while line := await self.process.stdout.readline():
                    reply = json.loads(line)
                    if "method" in reply:
                        self.model.notification(reply)
                    if reply.get("id") != self.seq:
                        continue
                    if error:=reply.get("error"):
                        kind = classify(str(error.get("message","")))
                        raise ProbeError(kind,method,error.get("code"))
                    self.log(method,start)
                    return reply.get("result",{})
                await self.stderr
                raise ProbeError(self.failure or "startup_error",method)
        except ProbeError as exc:
            self.log(method,start,exc.kind,exc.code)
            raise
        except (OSError,ValueError,TimeoutError) as exc:
            kind = "timeout" if isinstance(exc,TimeoutError) else "startup_error"
            self.log(method,start,kind)
            raise ProbeError(kind,method) from None

    async def close(self):
        if not self.process:
            return
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(),3)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()
        await self.stderr
