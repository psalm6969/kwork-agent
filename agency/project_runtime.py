"""Project commands never run in the owner's shell."""
import ast
import base64
from dataclasses import dataclass
from io import BytesIO
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
import zlib
from zipfile import ZipFile, ZipInfo, BadZipFile, ZIP_STORED, ZIP_DEFLATED

from .privacy import _secret_key, has_credentials, mask_for_project
from .wasm import Buffer, GuestError, PythonGuest


from contextvars import ContextVar
WIDE = ContextVar("universal_project",default=False)


BASE = (".py", ".md", ".html", ".css", ".js", ".json", ".txt", ".csv", ".sql", ".svg", ".jpg", ".jpeg", ".png")
EXTRA = (".ts",".tsx",".jsx",".mjs",".cjs",".toml",".ini",".yaml",".yml",".xml",
         ".sh",".rst",".scss",".tsv",".graphql",".vue",".rs",".go",".c",".h",".cpp")
SPECIAL = ("Makefile","Dockerfile","LICENSE","README")
NODE = (".js",".mjs",".cjs",".ts")


class ExportError(GuestError):
    """Recoverable structural error. Privacy and isolation errors remain fatal."""


def safe(name):
    parts = name.split("/")
    extra = WIDE.get() and (parts[-1] in SPECIAL or name.endswith(EXTRA))
    if (len(name) > 140 or len(parts) > 8 or not extra and not name.endswith(BASE)
            or any(not re.fullmatch(r"[a-zA-Z0-9_А-Яа-яЁё][a-zA-Z0-9_А-Яа-яЁё .-]*", x) or x.endswith((".", " "))
                   or x.upper().split(".")[0].rstrip() in {"CON", "PRN", "AUX", "NUL", "COM0", "LPT0",
                       *(f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10))}
                   for x in parts)):
        label = sha256(name.encode("utf8","replace")).hexdigest()[:16]
        rule = ("length" if len(name)>140 else "depth" if len(parts)>8 else
                "format" if not extra and not name.endswith(BASE) else "name")
        raise ExportError(f"Unsafe project path id={label} rule={rule}. Rename deliverable or move temporary data to /tmp")
    return name


RASTER = (".png", ".jpg", ".jpeg")


def file_bytes(name, text):
    if not name.endswith(RASTER):
        return text.encode()
    try:
        data = base64.b64decode(text, validate=True)
        if name.endswith(".png"):
            if not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
                raise ValueError
            width,height = (int.from_bytes(data[i:i+4],"big") for i in (16,20))
            if not 0 < width*height <= 16_000_000:
                raise ValueError
            offset, image = 8, bytearray()
            while offset<len(data):
                size=int.from_bytes(data[offset:offset+4],"big")
                end=offset+8+size
                chunk=data[offset+4:end]
                if end+4>len(data) or zlib.crc32(chunk)!=int.from_bytes(data[end:end+4],"big"):
                    raise ValueError
                offset=end+4
                if chunk[:4]==b"IDAT":
                    image.extend(chunk[4:])
                if chunk[:4]==b"IEND":
                    if size or offset!=len(data):
                        raise ValueError
                    break
            else:
                raise ValueError
            decoder=zlib.decompressobj()
            if not decoder.decompress(image,64<<20) or not decoder.eof or decoder.unused_data:
                raise ValueError
        # shortcut: structural JPEG checks only. Require a sandbox decoder before image qualification.
        elif not (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
                  and re.search(rb"\xff[\xc0-\xc3].{8,}?\xff\xda.{6,}",data,re.S)):
            raise ValueError
    except (ValueError,zlib.error):
        raise ExportError(f"Invalid raster id={sha256(name.encode()).hexdigest()[:16]}. Re-export a valid image") from None
    return data


def svg(text):
    from defusedxml.ElementTree import fromstring
    from xml.etree.ElementTree import ParseError
    try:
        root = fromstring(text, forbid_dtd=True)
    except (ValueError, ParseError) as exc:
        raise GuestError("Invalid SVG") from exc
    allowed = "svg g title desc path circle ellipse line rect polygon polyline text tspan defs linearGradient radialGradient stop clipPath mask".split()
    if not root.tag.endswith("}svg") or "<?" in text.removeprefix('<?xml version="1.0"?>'):
        raise GuestError("Unsupported SVG document")
    for element in root.iter():
        if element.tag.removeprefix("{http://www.w3.org/2000/svg}") not in allowed:
            raise GuestError("Active SVG element")
        for key, value in element.attrib.items():
            if (key.lower().startswith("on") or key.lower() in {"style","href","src"} or "}" in key
                    or re.search(r"(?i)url|javascript:|data:|\\|/\*", value) and not re.fullmatch(r"url\(#[\w-]+\)", value)):
                raise GuestError("Active SVG attribute")


def source_text(name, text):
    """Disambiguate Python syntax only. Never drop comments, values or existing checks."""
    if name.endswith(RASTER):
        file_bytes(name, text)
        return text
    if name.endswith(".svg"):
        svg(text)
    if name.endswith((".css",".html")):
        # Disambiguate CSS declaration starts in the scan copy only. Retain every value and key.
        def declarations(css):
            return re.sub(r"\{(?=\s*[a-zA-Z][\w-]*\s*:)", "{/**/", css)
        scan = declarations(text) if name.endswith(".css") else re.sub(
            r"(?is)<style\b[^>]*>.*?</style\s*>", lambda m: declarations(m[0]), text)
        text_to_check = scan
    else:
        text_to_check = text
    checked = mask_for_project(text_to_check)
    if checked == text_to_check:
        return text
    rule = "credential_or_sensitive_key"
    if checked == "[исключено: incomplete structured data]":
        rule = "incomplete_structured_data"
    elif checked == "[исключено: duplicate JSON keys]":
        rule = "duplicate_json_keys"
    elif checked == "[исключено: unstructured key/value pair]":
        rule = "unstructured_pair"
    label = name if re.fullmatch(r"(?:result|main|data|records|proofs|report|index|output|script)\.(?:json|py|csv|html|js|txt|md)",name) else sha256(name.encode()).hexdigest()[:16]
    error = GuestError(f"Project requires private review: file={label} rule={rule}")
    if not name.endswith(".py") or rule != "incomplete_structured_data":
        raise error
    try:
        before = ast.parse(text)
        lines = text.encode().split(b"\n")
        edits = []
        for node in ast.walk(before):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _secret_key(node.value) or has_credentials(node.value):
                    raise error
            if isinstance(node, ast.Name) and _secret_key(node.id):
                raise error
            if isinstance(node, (ast.ListComp, ast.List)):
                head = node.elt if isinstance(node, ast.ListComp) else next(iter(node.elts), None)
                if (isinstance(head, ast.Dict) and head.lineno == head.end_lineno
                        and lines[head.lineno-1][:head.col_offset].rstrip().endswith(b"[")):
                    # Insert only parentheses at token boundaries. Other edits may nest inside.
                    edits.append((head.lineno-1, head.col_offset, head.end_col_offset))
            if isinstance(node, ast.Slice) and (isinstance(node.lower, ast.Name) or
                    isinstance(node.lower, ast.Constant) and type(node.lower.value) is int):
                item = node.lower
                if isinstance(item, ast.Name) and _secret_key(item.id):
                    raise error
                edits.append((item.lineno-1, item.col_offset, item.end_col_offset))
            # Only single-line identifiers or script names. Never modify literal contents.
            if isinstance(node, ast.ListComp):
                first = node.elt
            elif isinstance(node, ast.Dict) and node.keys:
                first = node.keys[0]
            elif isinstance(node, ast.Subscript):
                first = node.slice
            elif isinstance(node, ast.List) and node.elts:
                first = node.elts[0]
            else:
                continue
            if (isinstance(first, ast.Constant) and isinstance(first.value, str)
                    and (first.value.isidentifier() or isinstance(node, ast.List) and re.fullmatch(r"\w+\.py", first.value))
                    and first.lineno == first.end_lineno
                    and (isinstance(node, (ast.Dict,ast.ListComp)) or lines[first.lineno-1][first.col_offset:first.col_offset+1] == b"'")
                    and lines[first.lineno-1][:first.col_offset].rstrip().endswith((b"{", b"["))):
                edits.append((first.lineno-1, first.col_offset, first.end_col_offset))
        if not edits:
            raise error
        if len(edits) > 1024:
            raise error
        inserts = [(line, start, b"(") for line, start, _ in edits]
        inserts.extend((line, end, b")") for line, _, end in edits)
        for line, pos, mark in sorted(inserts, reverse=True):
            raw = lines[line]
            lines[line] = raw[:pos] + mark + raw[pos:]
        updated = b"\n".join(lines).decode()
        if ast.dump(before) != ast.dump(ast.parse(updated)) or has_credentials(updated):
            raise error
        return updated
    except (SyntaxError, RecursionError, ValueError, OverflowError):
        raise error from None


def validate(tree):
    if not 1 <= len(tree) <= (1024 if WIDE.get() else 80):
        raise ExportError("File count outside limits. Keep deliverables only")
    if sum(len(t.encode()) for n,t in tree.items() if not n.endswith(RASTER)) > (4<<20 if WIDE.get() else 120000) or sum(len(t) for t in tree.values()) > (16<<20 if WIDE.get() else 4_000_000):
        raise ExportError("Project size outside limits")
    names = {safe(n).lower() for n in tree}
    if len(names) != len(tree) or any(x.startswith(y + "/") for x in names for y in names):
        raise ExportError("Path collision")
    if any("\0" in t for t in tree.values()):
        raise GuestError("Invalid project text")
    return {name: source_text(name, text) for name, text in tree.items()}


def unpack(data, *, web=False, evidence=None):
    if len(data) > (17<<20 if WIDE.get() else 4_000_000 if web else 1000000):
        raise GuestError("Archive too large")
    tree = {}
    try:
        with ZipFile(BytesIO(data)) as z:
            if evidence is not None and (z.namelist().count("evidence.xlsx") != 1 or
                    z.getinfo("evidence.xlsx").file_size != len(evidence) or z.read("evidence.xlsx") != evidence):
                raise GuestError("Changed evidence workbook")
            if len(z.infolist()) > (1200 if WIDE.get() else 120):
                raise GuestError("Too many entries")
            remaining = 16<<20 if WIDE.get() else 3_000_000 if web else 120000
            for e in z.infolist():
                if evidence is not None and e.filename == "evidence.xlsx":
                    continue
                if (e.orig_filename != e.filename or "\\" in e.filename or e.flag_bits & 1
                        or e.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                        or (e.external_attr >> 16) & 0o170000 not in (0, 0o100000, 0o040000)):
                    raise GuestError("Unsupported entry")
                if e.is_dir():
                    safe(e.filename + 'entry.txt')
                    continue
                if e.filename in tree or e.file_size > remaining:
                    raise GuestError("Duplicate or oversized source")
                remaining -= e.file_size
                name = safe(e.filename)
                data = z.read(e)
                tree[name] = base64.b64encode(data).decode() if name.endswith(RASTER) else data.decode("utf8")
    except (BadZipFile, NotImplementedError, zlib.error, EOFError) as exc:
        raise GuestError("Invalid project archive") from exc
    return validate(tree)


def pack(tree, *, evidence=None):
    out = BytesIO()
    with ZipFile(out, "w") as archive:
        if evidence is not None:
            archive.writestr(ZipInfo("evidence.xlsx"),evidence)
        for name, text in sorted(validate(tree).items()):
            archive.writestr(ZipInfo(name), file_bytes(name, text))
    return out.getvalue()


def edit(tree, edits):
    result = dict(tree)
    seen = set()
    for change in edits:
        name = safe(change["path"])
        if name in seen or name.startswith("vendor/"):
            raise GuestError("Duplicate or dependency edit")
        seen.add(name)
        if change["delete"]:
            del result[name]
        else:
            result[name] = change["text"]
    return validate(result)


@dataclass(frozen=True)
class Run:
    code: int
    out: str
    err: str


class ProjectPython(PythonGuest):
    """Fresh WASM memory, immutable project and stdlib per invocation."""
    tools = ("Python 3.13 WASI. Only python file.py [args] or python -m unittest ... in /project with vendor. "
             "No python -, -c, -m zipfile, sockets, subprocess or writes. The runtime packages the ZIP.")

    @staticmethod
    def validate_command(tree, argv, stdin):
        if not (2 <= len(argv) <= 32 and argv[0] == "python" and
                ((argv[1] in tree and argv[1].endswith(".py")) or argv[1:3] == ["-m", "unittest"])):
            raise GuestError("Unsupported project command. Use python <project-file.py> [args] or python -m unittest. "
                             "No python -, -c, zipfile or shell. The runtime packages the ZIP automatically.")
        if argv[1:3] == ["-m", "unittest"] and "-" in argv[3:]:
            raise GuestError("unittest cannot import '-' from stdin. Run python -m unittest <test_module> "
                             "with real tests in a project module, or run the CLI directly with example arguments.")
        if len(json.dumps(argv)) > 4096 or len(stdin.encode()) > 256000:
            raise GuestError("Oversized invocation")

    def run_command(self, tree, argv, stdin=""):
        self.validate_command(tree, argv, stdin)
        w = self.wasmtime
        out, err = Buffer(65536), Buffer(8192)
        with tempfile.TemporaryDirectory(prefix="order-run-") as tmp:
            root = Path(tmp) / "project"
            for name, text in validate(tree).items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(file_bytes(name, text))
            source = Path(tmp) / "stdin"
            source.write_bytes(stdin.encode())
            cfg = w.WasiConfig()
            cfg.argv = ["python", "-B", "-S", *argv[1:]]
            cfg.env = [("PYTHONPATH", "/project:/project/vendor:/lib/python3.13"), ("PYTHONIOENCODING", "utf-8")]
            cfg.preopen_dir(str(self.path / "lib"), "/lib", fs_mutable=False)
            cfg.preopen_dir(str(root), "/project", fs_mutable=False)
            cfg.preopen_dir(str(root), ".", fs_mutable=False)
            cfg.stdin_file = str(source)
            cfg.stdout_custom, cfg.stderr_custom = out.write, err.write
            store = w.Store(self.engine)
            store.set_limits(memory_size=self.memory, instances=1, tables=2, memories=1)
            store.set_fuel(self.fuel)
            store.set_wasi(cfg)
            status = 0
            try:
                self.linker.instantiate(store, self.module).exports(store)["_start"](store)
            except w.ExitTrap as exc:
                status = exc.code
            except (w.Trap, w.WasmtimeError):
                return Run(125, "", "WASI trap or fuel exhausted")
            finally:
                store.close()
            if out.overflow or err.overflow:
                return Run(125, "", "Output limit")
            return Run(status, out.data.decode("utf8", "replace"), err.data.decode("utf8", "replace"))
