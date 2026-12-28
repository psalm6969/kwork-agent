r"""Windows: .venv\Scripts\python.exe -B research_network.py vpn|direct|restored"""
import collections
import concurrent.futures
import ctypes as c
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import statistics
import struct
import sys
import threading
import time
from urllib.parse import urlsplit
from unittest.mock import patch

from agency.research import PublicResearch, ResearchError

ROOT = Path(__file__).resolve().parent / "work"
HASH = "78bb205e95ecf651e42a4be61b88be46617d3a61357ac2d4075d85be3f204050"
current = threading.local()
connect = socket.create_connection
wrap = ssl.SSLContext.wrap_socket


def adapter(ip):
    buf = c.create_string_buffer(1048576)
    size = c.c_ulong(len(buf))
    if not c.windll.iphlpapi.GetIpAddrTable(buf,c.byref(size),False):
        for i in range(struct.unpack_from("I",buf)[0]):
            addr,idx = struct.unpack_from("II",buf,4+i*24)
            if addr == ip:
                return idx


def tcp(addr,*args,**kw):
    row = current.row
    row["stage"] = "TCP"
    target = int.from_bytes(socket.inet_aton(addr[0]),"little")
    idx = c.c_ulong()
    if not c.windll.iphlpapi.GetBestInterface(target,c.byref(idx)):
        row["default_interface"] = idx.value
    # Observe the selected adapter even if the handshake never finishes.
    timer = threading.Timer(2, observe, (target,row,None))
    timer.start()
    try:
        s = connect(addr,*args,**kw)
    finally:
        timer.cancel()
        timer.join()
    row["stage"] = "TLS"
    observe(target,row,s.getsockname()[1])
    return s


def observe(target,row,local_port):
    buf = c.create_string_buffer(1048576)
    size = c.c_ulong(len(buf))
    if not c.windll.iphlpapi.GetExtendedTcpTable(buf,c.byref(size),0,2,5,0):
        for i in range(struct.unpack_from("I",buf)[0]):
            state,ip,port,remote,dest,pid = struct.unpack_from("6I",buf,4+i*24)
            match = state==3 if local_port is None else socket.ntohs(port&65535)==local_port
            if (match and remote==target
                    and socket.ntohs(dest&65535)==443 and pid==os.getpid()):
                row.update(pid=pid,interface=adapter(ip),tcp_state=state)
                break


def tls(*a,**kw):
    s = wrap(*a,**kw)
    current.row["stage"] = "HTTP"
    return s


class Monitor(PublicResearch):
    def _external(self, url):
        if not self.trace_network:
            return self._download(self._validate(url))
        self.worker_trace = {}
        try:
            return super()._external(url)
        finally:
            current.row.update(self.worker_trace)

    def _request(self,url):
        current.row = {"robots":urlsplit(url).path=="/robots.txt","stage":"DNS"}
        self.trace.append(current.row)
        start = time.monotonic()
        try:
            response = super()._request(url)
            current.row["http"] = response[0]
            return response
        finally:
            current.row["seconds"] = round(time.monotonic()-start,3)


def check(group, use_worker):
    host,urls = group
    reader = Monitor({host})
    reader.trace_network = use_worker
    reader.page_budget = 8<<20
    rows = []
    for url in urls:
        reader.trace = []
        started = time.monotonic()
        try:
            reader.fetch(url)
            status = "ok"
        except (ResearchError, OSError, ValueError) as exc:
            status = str(exc)[:100]
        rows.append(dict(url=url,status=status,seconds=round(time.monotonic()-started,3),requests=reader.trace))
        if status!="ok" and (host not in reader.robots or any(
                item.get("http") in (401,403,429) for item in reader.trace)):
            rows.extend(dict(url=u,status="skipped",requests=[]) for u in urls[len(rows):])
            break
    return rows


def main(label):
    if label not in ("vpn","direct","restored","fetcher"):
        raise ValueError("Unknown pass")
    urls = [u for name in ("diagnostics","pages") for u in json.loads(
        (ROOT/"stage11-final-proof"/(name+".json")).read_text(encoding="utf8"))]
    if hashlib.sha256("\n".join(urls).encode()).hexdigest()!=HASH:
        raise ValueError("Source manifest changed")
    assert len(urls)==len(set(urls))==20
    groups = collections.defaultdict(list)
    for u in urls:
        groups[urlsplit(u).hostname].append(u)
    folder = ROOT/"research-network"
    folder.mkdir(exist_ok=True)
    exe = c.create_unicode_buffer(2048)
    c.windll.kernel32.GetModuleFileNameW(None,exe,len(exe))
    report = dict(label=label,manifest=HASH,exe=exe.value,started=time.time())
    if label == "fetcher":
        report["exe"] = str(ROOT/"research-fetcher"/"research-fetcher.exe")
    print(label,exe.value,flush=True)
    with patch.object(socket,"create_connection",tcp),patch.object(ssl.SSLContext,"wrap_socket",tls):
        # Egress check is independent of the 20-source sample. No IP in the report.
        probe = Monitor({"api.ipify.org"})
        probe.trace_network = label == "fetcher"
        probe.trace = []
        try:
            status,_,body = probe._request("https://api.ipify.org/")
            if status==200:
                ip = ipaddress.ip_address(body.decode().strip())
                report["egress"] = hashlib.sha256(ip.packed).hexdigest()
        except (ResearchError,ValueError,OSError):
            pass
        report["probe"] = probe.trace
        start = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            rows = [r for group in pool.map(check,groups.items(),[label=="fetcher"]*len(groups)) for r in group]
        report.update(rows=rows,elapsed=round(time.monotonic()-start,2))
    file = folder/f"{label}-{int(report['started'])}.json"
    file.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf8")
    ok = [r["seconds"] for r in rows if r["status"]=="ok"]
    print(file, len(ok),statistics.median(ok) if ok else None,report["elapsed"])


if __name__=="__main__":
    main(sys.argv[1])
