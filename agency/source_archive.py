"""Order-scoped source snapshots. Only the trusted downloader writes response bytes."""
from datetime import date
from hashlib import sha256
import json
import subprocess
import sys
from .research import ResearchError
from .discovery import extract


class SourceArchive:
    def __init__(self, store, scope):
        if not store.simulation:
            raise ResearchError("Public trial storage only")
        self.store, self.scope = store, scope
        with store.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS public_sources(
              scope TEXT, url TEXT, day TEXT, digest TEXT, body BLOB,
              PRIMARY KEY(scope,url,day))""")
            db.execute("""CREATE TABLE IF NOT EXISTS public_search(
              scope TEXT, query TEXT, day TEXT, hits TEXT, PRIMARY KEY(scope,query,day))""")
            db.execute("""CREATE TABLE IF NOT EXISTS public_workspace(
              scope TEXT, step TEXT, digest TEXT, snapshot BLOB, PRIMARY KEY(scope,step))""")

    def save_workspace(self, step, tree):
        raw = json.dumps(tree,ensure_ascii=False,sort_keys=True).encode()
        if len(raw)>24<<20:
            raise ResearchError("Workspace too large")
        self.store.write("INSERT OR REPLACE INTO public_workspace VALUES(?,?,?,?)",
                         (self.scope,step,sha256(raw).hexdigest(),raw))

    def workspace(self, step):
        rows = self.store.query("SELECT snapshot,digest FROM public_workspace WHERE scope=? AND step=?",
                                (self.scope,step))
        if rows:
            raw = rows[0]["snapshot"]
            if sha256(raw).hexdigest()!=rows[0]["digest"]:
                raise ResearchError("Workspace checkpoint changed")
            return json.loads(raw)

    def searches(self):
        return {row["query"]:json.loads(row["hits"]) for row in self.store.query(
            "SELECT query,hits FROM public_search WHERE scope=? AND day=?", (self.scope,date.today().isoformat()))}

    def remember(self, query, hits):
        if hits:
            self.store.write("INSERT OR IGNORE INTO public_search VALUES(?,?,?,?)",
                             (self.scope,query,date.today().isoformat(),json.dumps(hits)))

    def links(self, url):
        rows = self.store.query("SELECT hits FROM public_search WHERE scope=? AND query=? AND day=?",
                                (self.scope,"links:"+url,date.today().isoformat()))
        return json.loads(rows[0]["hits"]) if rows else []

    def save(self, url, raw):
        day = date.today().isoformat()
        with self.store.connection(immediate=True) as db:
            used = db.execute("SELECT coalesce(sum(length(body)),0) FROM public_sources WHERE scope=?",
                              (self.scope,)).fetchone()[0]
            if used + len(raw) > 256 << 20:
                raise ResearchError("Source storage exhausted")
            db.execute("INSERT OR IGNORE INTO public_sources VALUES(?,?,?,?,?)",
                       (self.scope,url,day,sha256(raw).hexdigest(),raw))
        return self.read(url)

    def saved_urls(self):
        return [r["url"] for r in self.store.query("SELECT url FROM public_sources WHERE scope=? AND day=?",
                                                   (self.scope,date.today().isoformat()))]

    def body(self, url):
        rows = self.store.query("SELECT body,digest FROM public_sources WHERE scope=? AND url=? AND day=?",
                                (self.scope,url,date.today().isoformat()))
        if rows:
            raw, digest = rows[0]["body"], rows[0]["digest"]
            if sha256(raw).hexdigest() != digest:
                raise ResearchError("Source snapshot changed")
            return raw,digest

    def read(self, url):
        if snapshot := self.body(url):
            raw, digest = snapshot
            if raw.startswith(b"%PDF-"):
                return pdf_text(raw), digest
            return extract(raw,blocks=True),digest


def pdf_text(raw):
    # Parse document bytes in a short-lived process. No host paths or credentials are passed.
    if not raw.startswith(b"%PDF-") or len(raw)>8<<20:
        raise ResearchError("Invalid public PDF")
    script = """
import io, sys
from pypdf import PdfReader
reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
if reader.is_encrypted or len(reader.pages)>100:
    raise ValueError()
parts, size = [], 0
for page in reader.pages:
    text = " ".join(page.extract_text().split())
    size += len(text)
    if size > 1_000_000:
        raise ValueError()
    parts.append(text)
sys.stdout.buffer.write("\\n".join(parts).encode())
"""
    try:
        result = subprocess.run([sys.executable,"-I","-B","-c",script],input=raw,stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,timeout=15,check=True)
    except (OSError,subprocess.SubprocessError):
        raise ResearchError("Public PDF cannot be parsed safely") from None
    if not result.stdout.strip():
        raise ResearchError("No readable PDF text")
    return result.stdout.decode()
