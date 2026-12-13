"""Project commands never run in the owner's shell."""
import ast
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import zlib
from zipfile import ZipFile, ZipInfo, BadZipFile, ZIP_STORED, ZIP_DEFLATED

from .privacy import _secret_key, has_credentials, mask
from .wasm import Buffer, GuestError, PythonGuest


def safe(name):
    parts = name.split("/")
    if (len(name) > 140 or len(parts) > 8 or not name.endswith(
            (".py", ".md", ".html", ".css", ".js", ".json", ".txt", ".csv", ".sql"))
            or any(not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", x) or x.endswith(".")
                   or x.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", "COM0", "LPT0",
                       *(f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10))}
                   for x in parts)):
        raise GuestError("Unsafe project path")
    return name


def source_text(name, text):
    """Disambiguate Python syntax only. Never drop comments, values or existing checks."""
    if not has_credentials(text):
        return text
    error = GuestError("Project requires private review")
    if not name.endswith(".py") or mask(text) != "[исключено: incomplete structured data]":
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
            if isinstance(node, ast.Slice) and isinstance(node.lower, ast.Name):
                item = node.lower
                if _secret_key(item.id):
                    raise error
                edits.append((item.lineno-1, item.col_offset, item.end_col_offset))
            # Only unambiguous, single-line Python identifiers. Never modify literal contents.
            if isinstance(node, ast.Dict) and node.keys:
                first = node.keys[0]
            elif isinstance(node, ast.Subscript):
                first = node.slice
            elif isinstance(node, ast.List) and node.elts:
                first = node.elts[0]
            else:
                continue
            if (isinstance(first, ast.Constant) and isinstance(first.value, str)
                    and first.value.isidentifier() and first.lineno == first.end_lineno
                    and (isinstance(node, ast.Dict) or lines[first.lineno-1][first.col_offset:first.col_offset+1] == b"'")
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
    if not 1 <= len(tree) <= 80 or sum(len(t.encode()) for t in tree.values()) > 120000:
        raise GuestError("Project size outside limits")
    names = {safe(n).lower() for n in tree}
    if len(names) != len(tree) or any(x.startswith(y + "/") for x in names for y in names):
        raise GuestError("Path collision")
    if any("\0" in t for t in tree.values()):
        raise GuestError("Invalid project text")
    return {name: source_text(name, text) for name, text in tree.items()}


def unpack(data):
    if len(data) > 1000000:
        raise GuestError("Archive too large")
    tree = {}
    try:
        with ZipFile(BytesIO(data)) as z:
            if len(z.infolist()) > 120:
                raise GuestError("Too many entries")
            remaining = 120000
            for e in z.infolist():
                if (e.orig_filename != e.filename or "\\" in e.filename or e.flag_bits & 1
                        or e.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                        or (e.external_attr >> 16) & 0o170000 not in (0, 0o100000, 0o040000)):
                    raise GuestError("Unsupported entry")
                if e.is_dir():
                    continue
                if e.filename in tree or e.file_size > remaining:
                    raise GuestError("Duplicate or oversized source")
                remaining -= e.file_size
                tree[safe(e.filename)] = z.read(e).decode("utf8")
    except (BadZipFile, NotImplementedError, zlib.error, EOFError) as exc:
        raise GuestError("Invalid project archive") from exc
    return validate(tree)


def pack(tree):
    out = BytesIO()
    with ZipFile(out, "w") as archive:
        for name, text in sorted(validate(tree).items()):
            archive.writestr(ZipInfo(name), text.encode())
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
    tools = "Python 3.13 WASI. python file.py [args] or python -m unittest ...; /project, vendor, no sockets, subprocess or writes."

    def run_command(self, tree, argv, stdin=""):
        if not (2 <= len(argv) <= 32 and argv[0] == "python" and
                ((argv[1] in tree and argv[1].endswith(".py")) or argv[1:3] == ["-m", "unittest"])):
            raise GuestError("Unsupported project command")
        if len(json.dumps(argv)) > 4096 or len(stdin.encode()) > 256000:
            raise GuestError("Oversized invocation")
        w = self.wasmtime
        out, err = Buffer(65536), Buffer(8192)
        with tempfile.TemporaryDirectory(prefix="order-run-") as tmp:
            root = Path(tmp) / "project"
            for name, text in validate(tree).items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(text.encode())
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
