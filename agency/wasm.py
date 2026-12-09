"""Run model-generated Python with no host filesystem or network capability."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile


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
        if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > 40_000:
            raise GuestError("Ожидается непустой Python-скрипт размером до 40 КБ")
        paths = [Path(path) for path in inputs]
        if len(paths) > 16 or len({p.name for p in paths}) != len(paths):
            raise GuestError("Недопустимый список входных файлов")
        if any(p.is_symlink() or not p.is_file() for p in paths) or sum(p.stat().st_size for p in paths) > MAX_INPUT:
            raise GuestError("Входной файл недоступен или вход превышает лимит")
        out, err = Buffer(MAX_OUTPUT), Buffer(6_000)
        with TemporaryDirectory(prefix="kwork-wasi-input-") as temporary:
            for source in paths:
                shutil.copyfile(source, Path(temporary) / source.name)
            w = self.wasmtime
            config = w.WasiConfig()
            config.argv = ["python", "-B", "-S", "-c", code]
            config.env = [("PYTHONPATH", "/lib/python3.13"), ("PYTHONIOENCODING", "utf-8")]
            config.preopen_dir(str(self.path / "lib"), "/lib", fs_mutable=False)
            config.preopen_dir(temporary, "/data", fs_mutable=False)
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
                    detail = err.data.decode("utf-8", errors="replace").strip().splitlines()
                    raise GuestError(detail[-1][:240] if detail else f"WASI exit {exc.code}") from None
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
