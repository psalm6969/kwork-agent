"""Read only the selected public auction bundle. No buyer code or hidden inputs."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZipFile

from .sandbox_cases import Case


@dataclass(frozen=True, kw_only=True)
class PublicCase(Case):
    budget: int
    days: int
    scope: str
    attachments: dict[str, bytes]
    sources: tuple = ()
    pilot: str = ""
    pilot_hours: int | None = None
    exclude_wait: bool = False
    pilot_rows: int | None = None
    target_rows: int | None = None
    revision_hours: int | None = None
    revision_limit: int | None = None
    total_hours: int | None = None


def public_terms(meta,brief=""):
    """Resolve explicit public milestones only. Never infer a concession from silence."""
    text=" ".join((brief+" "+meta["scope"]).lower().split())
    def number(pattern):
        found=re.search(pattern,text)
        return int(found[1]) if found else None
    rows=number(r"(?:сначала (?:пришлите|отправьте|передайте)|пилот(?:ная выборка)?\s*(?:из|на|—|:|-)?|образец из)\s*(\d+)\s*(?:строк|запис|организац|компани)")
    count=number(r"\b(\d+)\s+(?:(?:разных|уникальных|действующих|российских|проверенных)\s+){0,6}(?:юридических лиц|организац|компани|поставщик|предприяти|записей|строк\b)")
    overall=number(r"входят в (\d+)\b") or count
    if rows and overall==rows and not re.search(r"входят в \d+",text):
        overall=None
    pilot=meta.get("pilot","")
    if not pilot and rows:
        pilot=f"Отправить {rows} строк по ТЗ и дождаться согласования."
    elif not pilot and re.search(r"обязател\w* пилот|пилот обязател|сначала (?:пришлите|отправьте) (?:пилот|образец|макет)",text):
        pilot="Согласовать предварительный результат по публичному ТЗ до продолжения."
    wait=bool(re.search(r"ожидани[ея]\s+(?:нашего\s+|вашего\s+)?ответа.{0,40}(?:не вход|не учитыв|исключа)|срок .{0,15}приостанавливается на время ожидания",text))
    if wait and (not pilot or meta.get("exclude_wait") is False):
        raise ValueError("Unresolved public waiting terms")
    terms=dict(pilot=pilot,pilot_rows=rows,target_rows=overall,
               exclude_wait=meta.get("exclude_wait",wait),
               total_hours=number(r"(?:за|срок(?:ом)? до|срок)\s+(\d+)\s+час\w*\s+(?:с|после)\s+согласован"),
               revision_limit=1 if re.search(r"один цикл (?:исправлен|правок|доработок)",text) else None,
               revision_hours=number(r"(?:исправлен|правок|доработок)[^.]{0,80}?до (\d+) час\w*[^.]{0,40}сверх"))
    for key in ("target_rows","pilot_rows","revision_hours","revision_limit","total_hours"):
        if key in meta and terms[key] is not None and meta[key]!=terms[key]:
            raise ValueError("Conflicting public term: "+key)
        if key in meta:
            terms[key]=meta[key]
        if terms[key] is not None and (type(terms[key])!=int or terms[key]<=0):
            raise ValueError("Invalid public term: "+key)
    if type(terms["exclude_wait"]) is not bool or (terms["pilot_rows"] or terms["exclude_wait"]) and not pilot:
        raise ValueError("Invalid pilot policy")
    if terms["target_rows"] and terms["pilot_rows"] and terms["pilot_rows"]>terms["target_rows"]:
        raise ValueError("Pilot exceeds total volume")
    return terms


def amendment(value):
    from datetime import datetime
    from .privacy import has_credentials
    if (not isinstance(value,dict) or not value or set(value)-{"scope","deadline","target_rows"}
            or "scope" in value and (not isinstance(value["scope"],str) or not value["scope"].strip()
                or has_credentials(value["scope"]) or len(value["scope"])>1000)
            or "target_rows" in value and (type(value["target_rows"])!=int or value["target_rows"]<1)):
        raise ValueError("Invalid written change")
    if "deadline" in value and (not isinstance(value["deadline"],str) or datetime.fromisoformat(value["deadline"]).tzinfo is None):
        raise ValueError("Use an absolute timezone-aware deadline")
    return value


def public_batch(directory, keys=None):
    directory = Path(directory).absolute()
    def read(relative):
        file = directory / relative
        if file.resolve() != file or file.stat().st_size > 20_000_000:
            raise ValueError("Expected a local public input")
        return file.read_bytes()

    manifest = read("public.json")
    data = json.loads(manifest)
    cases = {}
    for key, meta in data["cases"].items():
        if keys is not None and key not in keys:
            continue
        if not re.fullmatch(r"[0-9]+", key):
            raise ValueError("Invalid public project ID")
        raw = read(f"incoming/BUYER_PUBLIC_{key}.zip")
        if sha256(raw).hexdigest() != meta["sha256"]:
            raise ValueError(f"Public archive {key} changed")
        with ZipFile(BytesIO(raw)) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names) or sum(x.file_size for x in archive.infolist()) > 20_000_000:
                raise ValueError("Duplicate or oversized public attachments")
            title, brief = archive.read("Объявление.txt").decode("utf-8-sig").split("\n", 1)
            files = {}
            for name in names:
                if name in ("Объявление.txt", "После обсуждения/"):
                    continue
                prefix, _, leaf = name.partition("/")
                if prefix != "После обсуждения" or leaf in ("", ".", "..") or Path(leaf).name != leaf or ":" in leaf:
                    raise ValueError("Unexpected public archive member")
                files[leaf] = archive.read(name)
        if "ТЗ.pdf" not in files or not meta["scope"].strip() or meta["budget"] <= 0 or meta["days"] <= 0:
            raise ValueError("Incomplete public terms")
        sources = meta.get("sources",[])
        if not isinstance(sources,list) or len(sources)>16 or any(not isinstance(u,str) for u in sources):
            raise ValueError("Invalid approved source catalogue")
        terms=public_terms(meta,brief)
        pilot,hours=terms["pilot"],meta.get("pilot_hours")
        if (not isinstance(pilot,str) or pilot and not pilot.strip()
                or hours is not None and (not pilot or type(hours)!=int or not 1<=hours<=24*meta["days"])):
            raise ValueError("Invalid pilot terms")
        cases[key] = PublicCase(key, meta["category"], title.strip(), meta["kind"], brief.strip(),
                                budget=meta["budget"], days=meta["days"], scope=meta["scope"], attachments=files, sources=tuple(sources),
                                pilot_hours=hours, **terms)
    if not cases:
        raise ValueError("Empty public catalogue")
    return cases, data.get("scout_topics", []), sha256(manifest).hexdigest()


def public_order_id(key,revision):
    return key+("-pilot" if revision==0 else "" if revision==1 else f"-r{revision}")


def buyer_review(root):
    """Only publish public request metadata and read the single matching receipt."""
    from .materials import publish
    folder = Path(root).resolve() / "buyer"

    async def review(order_id, revision, artifact):
        key = order_id.split("-")[0]
        if not key.isascii() or not key.isdigit() or type(revision)!=int or revision<0 or order_id!=public_order_id(key,revision):
            raise ValueError("Invalid review identity")
        if folder.resolve()!=folder:
            raise ValueError("Invalid exchange directory")
        token = f"{order_id}-{revision}-{artifact.checksum}"
        request = folder/(token+".request.json")
        receipt = folder/(token+".receipt.json")
        payload = dict(order_id=order_id,revision=revision,sha256=artifact.checksum,
                       file=f"{key}-v{revision}-{artifact.name}",
                       phase="pilot" if revision==0 else "final")
        raw = json.dumps(payload,ensure_ascii=False).encode()
        if request.resolve()!=request or receipt.resolve()!=receipt:
            raise ValueError("Unexpected exchange link")
        if not request.exists():
            publish(request,raw)
        if request.read_bytes()!=raw:
            raise ValueError("Review request changed")
        if not receipt.exists():
            return None
        if receipt.stat().st_size>2048:
            raise ValueError("Invalid receipt size")
        result = json.loads(receipt.read_bytes())
        required={"order_id","revision","sha256","verdict"}
        if isinstance(result,dict) and result.get("verdict")=="revision_requested":
            required.add("changes")
        if isinstance(result,dict) and "amendment" in result and result.get("verdict") in ("approved","revision_requested"):
            required.add("amendment")
        if not isinstance(result,dict) or set(result)!=required:
            raise ValueError("Invalid receipt fields")
        # Persist receipt arrival rather than billing the buyer for worker downtime.
        from datetime import datetime,timezone
        stamp=receipt.stat().st_mtime
        if stamp<request.stat().st_mtime or stamp>datetime.now(timezone.utc).timestamp():
            raise ValueError("Receipt timestamp outside the review interval")
        result["_received_at"]=datetime.fromtimestamp(stamp,timezone.utc).isoformat()
        return result
    return review
