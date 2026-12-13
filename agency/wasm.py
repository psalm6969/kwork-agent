"""Run model-generated Python with no host filesystem or network capability."""
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from .materials import Material


RELEASE = "3.13.15"
ARCHIVE = f"python-{RELEASE}-wasi_sdk-24.zip"
URL = f"https://github.com/brettcannon/cpython-wasi-build/releases/download/v{RELEASE}/{ARCHIVE}"
HASH = "67e1c32a85d5e0600c0939f5fd4023ca0127f1a9e81f5499697467bda67af78d"
RUNTIME = Path(__file__).resolve().parents[1] / "state" / "runtime" / f"cpython-wasi-{RELEASE}"
MAX_INPUT = 4_000_000
MAX_OUTPUT = 500_000


class GuestError(RuntimeError):
    pass


def install(directory=RUNTIME):
    """Install a digest-pinned distribution; none of its files run natively."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / "distribution.zip"
    if not archive.exists():
        with urlopen(URL, timeout=40) as remote:
            content = remote.read(15_000_000)
        if sha256(content).hexdigest() != HASH:
            raise GuestError("Контрольная сумма дистрибутива WASI не совпала")
        archive.write_bytes(content)
    if sha256(archive.read_bytes()).hexdigest() != HASH:
        raise GuestError("Контрольная сумма локального архива WASI не совпала")
    if (directory / "dist").is_dir():
        return directory / "dist"
    with TemporaryDirectory(dir=directory) as temporary, ZipFile(archive) as bundle:
        target = Path(temporary) / "dist"
        bundle.extractall(target)
        target.replace(directory / "dist")
    return directory / "dist"


class Buffer:
    def __init__(self, limit):
        self.limit = limit
        self.data = bytearray()
        self.overflow = False

    def write(self, chunk):
        room = self.limit - len(self.data)
        self.data.extend(chunk[:room])
        self.overflow |= len(chunk) > room
        return len(chunk)


# /data is a compatibility view inside the isolated WASM instance. No host
# data directory or writable handle is granted. The Python shim is not the
# security boundary: bypassing it leaves only the read-only stdlib preopen.
_BOOTSTRAP = r"""
import sys, os, io, builtins, binascii
code = sys.argv[1]
files = {name: binascii.a2b_base64(encoded)
         for name, encoded in os.environ.items() if name.startswith("/data/")}
for name in files:
    del os.environ[name]
sys.argv[:] = ['-c']
native_open, native_list, native_stat = io.open, os.listdir, os.stat

def data_open(path, mode='r', buffering=-1, encoding=None, errors=None, newline=None,
              closefd=True, opener=None):
    name = None if isinstance(path, int) else os.fsdecode(path)
    if name not in files:
        return native_open(path, mode, buffering, encoding, errors, newline, closefd, opener)
    if mode not in ('r', 'rt', 'rb', 'br', 'tr'):
        raise PermissionError(name)
    buf = io.BytesIO(files[name])
    buf.name = name
    return buf if 'b' in mode else io.TextIOWrapper(buf, encoding or 'utf-8', errors, newline)

def data_list(path='.'):
    if path in ('/data', '/data/'):
        return [name[6:] for name in files]
    return native_list(path)

def data_stat(path, *args, **kwargs):
    name = None if isinstance(path, int) else os.fsdecode(path)
    if name in files or name == '/data':
        mode = 0o100444 if name in files else 0o40555
        return os.stat_result((mode, 0, 0, 1, 0, 0, len(files.get(name, b'')), 0, 0, 0))
    return native_stat(path, *args, **kwargs)

builtins.open = io.open = data_open
os.listdir, os.stat = data_list, data_stat
exec(compile(code, '<order>', 'exec'), {'__name__': '__main__'})
"""


def guest_files(inputs):
    if len(inputs) > 16:
        raise GuestError("Слишком много входных файлов")
    entries, names, size = [], set(), 0
    for item in inputs:
        if not isinstance(item, Material):
            path = Path(item)
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_INPUT:
                raise GuestError("Входной файл недоступен или вход превышает лимит")
            item = Material(path.name, path.read_bytes())
        name = item.name
        size += len(item.data)
        if (size > MAX_INPUT or not name or name in {".", ".."} or name.casefold() in names
                or any(ch in name for ch in "/\\:=\x00")):
            raise GuestError("Недопустимый список входных файлов")
        names.add(name.casefold())
        entries.append(("/data/" + name, b64encode(item.data).decode("ascii")))
    return entries


class PythonGuest:
    def __init__(self, dist=None, *, fuel=3_000_000_000, memory=96 * 1024 * 1024):
        path = Path(dist or RUNTIME / "dist")
        if not (path / "python.wasm").is_file():
            raise GuestError("Сначала установите WASI через sandbox runtime-install")
        import wasmtime

        config = wasmtime.Config()
        config.consume_fuel = True
        self.wasmtime, self.path, self.fuel, self.memory = wasmtime, path, fuel, memory
        self.engine = wasmtime.Engine(config)
        self.module = wasmtime.Module.from_file(self.engine, path / "python.wasm")
        self.linker = wasmtime.Linker(self.engine)
        self.linker.define_wasi()

    def run(self, code, inputs):
        if not isinstance(code, str) or not code.strip() or "\x00" in code or len(code.encode("utf-8")) > 40_000:
            raise GuestError("Ожидается непустой Python-скрипт размером до 40 КБ")
        entries = guest_files(inputs)
        out, err = Buffer(MAX_OUTPUT), Buffer(6_000)
        w = self.wasmtime
        config = w.WasiConfig()
        config.argv = ["python", "-B", "-S", "-c", _BOOTSTRAP, code]
        config.env = [("PYTHONPATH", "/lib/python3.13"), ("PYTHONIOENCODING", "utf-8"), *entries]
        config.preopen_dir(str(self.path / "lib"), "/lib", fs_mutable=False)
        config.stdout_custom = out.write
        config.stderr_custom = err.write
        store = w.Store(self.engine)
        store.set_fuel(self.fuel)
        store.set_limits(memory_size=self.memory, instances=1, tables=2, memories=1)
        store.set_wasi(config)
        try:
            self.linker.instantiate(store, self.module).exports(store)["_start"](store)
        except w.ExitTrap as exc:
            if exc.code:
                # A guest can print arbitrary order data to stderr. Never feed it back to the model.
                raise GuestError(f"WASI exit {exc.code}") from None
        except (w.Trap, w.WasmtimeError) as exc:
            details = [line.strip() for line in str(exc).splitlines() if line.strip()]
            raise GuestError(details[-1][:240]) from None
        finally:
            store.close()
        if out.overflow:
            raise GuestError("Превышен лимит размера результата")
        try:
            result = json.loads(out.data)
        except (ValueError, UnicodeError, RecursionError):
            raise GuestError("Скрипт должен вывести один JSON в UTF-8") from None
        if not isinstance(result, dict):
            raise GuestError("Ожидается один JSON-объект")
        return result
