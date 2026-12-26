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


def public_batch(directory):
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
        pilot, hours = meta.get("pilot",""), meta.get("pilot_hours")
        if (not isinstance(pilot,str) or pilot and not pilot.strip()
                or hours is not None and (not pilot or type(hours)!=int or not 1<=hours<=24*meta["days"])):
            raise ValueError("Invalid pilot terms")
        cases[key] = PublicCase(key, meta["category"], title.strip(), meta["kind"], brief.strip(),
                                budget=meta["budget"], days=meta["days"], scope=meta["scope"], attachments=files, sources=tuple(sources),
                                pilot=pilot, pilot_hours=hours)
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
        if not isinstance(result,dict) or set(result)!=required:
            raise ValueError("Invalid receipt fields")
        return result
    return review
