import base64
import hashlib
import urllib.request
from pathlib import Path

PACKAGES = (
    ("https://files.pythonhosted.org/packages/1a/b2/3b613e8a32f9de30d202ae40031f4946248eb716797a3ecb4fc9d9610ef5/idna-3.21-py3-none-any.whl",
     "sha256", "387ab0bbea1ee7a196ea5b24eb007bad0242cc3127fe96713939942bc9e720d7"),
    ("https://registry.npmjs.org/semver/-/semver-7.8.6.tgz", "sha512",
     base64.b64decode("9lpSSU4Mly3mrtruwLs1eLK6+gzbzqeBFwRNjIjE+9LuDpWdYctrQlQ3ej1Ilgi7gknpsTRnPoLP8DpCHqHIJw==").hex()),
)


def download(directory):
    for url, alg, checksum in PACKAGES:
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read(1_000_001)
        if len(data) > 1_000_000 or hashlib.new(alg, data).hexdigest() != checksum:
            raise ValueError("Dependency digest mismatch")
        (Path(directory) / url.rsplit("/", 1)[1]).write_bytes(data)
