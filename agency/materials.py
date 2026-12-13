"""Private immutable file values and bounded publication at order boundaries."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, TextIOWrapper
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace


@dataclass(frozen=True, slots=True)
class Material:
    name: str
    data: bytes

    def __post_init__(self):
        if type(self.data) is not bytes:
            raise TypeError("Expected immutable bytes")

    @property
    def suffix(self):
        return Path(self.name).suffix

    @property
    def checksum(self):
        return sha256(self.data).hexdigest()

    def stat(self):
        return SimpleNamespace(st_size=len(self.data))

    def read_bytes(self):
        return self.data

    def open(self, mode="r", *, encoding="utf-8", newline=None):
        if mode == "rb":
            return BytesIO(self.data)
        if mode != "r":
            raise PermissionError("Read-only order material")
        return TextIOWrapper(BytesIO(self.data), encoding=encoding, newline=newline)

    def read_text(self, encoding="utf-8"):
        with self.open(encoding=encoding) as stream:
            return stream.read()

    def write_text(self, *args, **kwargs):
        raise PermissionError("Read-only order material")


def reader(source):
    return BytesIO(source.data) if isinstance(source, Material) else source


class OutputBuffer(BytesIO):
    """Binary workbook/XML sink with a text adapter for deterministic tools."""

    def write_text(self, text, encoding="utf-8"):
        return self.write(text.encode(encoding))

    @contextmanager
    def open(self, mode, *, encoding, newline):
        assert mode == "w"
        stream = TextIOWrapper(self, encoding=encoding, newline=newline)
        try:
            yield stream
        finally:
            stream.detach()


def publish(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(data)
    try:
        temp.replace(path)
        if path.read_bytes() != data:
            raise OSError("Файл изменился при публикации")
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def order_lock(directory):
    """Non-blocking OS lock released on crash, shared by all agency processes."""
    path = directory / ".processing.lock"
    if path.resolve() != path:
        raise OSError("Недопустимый путь блокировки")
    with path.open("a+b") as file:
        file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
