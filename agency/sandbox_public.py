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
        cases[key] = PublicCase(key, meta["category"], title.strip(), meta["kind"], brief.strip(),
                                budget=meta["budget"], days=meta["days"], scope=meta["scope"], attachments=files, sources=tuple(sources))
    if not cases:
        raise ValueError("Empty public catalogue")
    return cases, data.get("scout_topics", []), sha256(manifest).hexdigest()
