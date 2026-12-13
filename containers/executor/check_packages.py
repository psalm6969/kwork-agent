"""Verify package installation with closed registries. No client inputs or lifecycle scripts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from packages import download


def main():
    with tempfile.TemporaryDirectory(prefix="agency-deps-") as folder:
        cwd = Path(folder)
        download(cwd)
        node = Path(shutil.which("node")).resolve()
        npm = node.parent / "node_modules/npm/bin/npm-cli.js"
        env = {k:v for k,v in os.environ.items() if k.lower() in {"systemroot","windir","comspec","pathext"}}
        env.update(PATH=str(node.parent), HOME=folder, USERPROFILE=folder, APPDATA=folder,
                   LOCALAPPDATA=folder, TMP=folder, TEMP=folder, PIP_CONFIG_FILE=os.devnull,
                   npm_config_cache=str(cwd/"cache"), npm_config_userconfig=str(cwd/"empty.ini"),
                   npm_config_globalconfig=str(cwd/"global.ini"))
        (cwd/"package.json").write_text('{"private":true}')
        commands = [
            [sys.executable, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
             "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", "--target", "vendor",
             "idna-3.21-py3-none-any.whl"],
            [str(node), str(npm), "install", "--offline", "--no-audit", "--no-fund", "--ignore-scripts",
             "--no-package-lock", "./semver-7.8.6.tgz"],
        ]
        for cmd in commands:
            result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=45)
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors="replace")[-450:])
        if (not (cwd/"vendor/idna/core.py").is_file()
                or not (cwd/"vendor/idna-3.21.dist-info/METADATA").is_file()
                or json.loads((cwd/"node_modules/semver/package.json").read_text())["version"] != "7.8.6"):
            raise RuntimeError("Package files missing")
        print("Verified offline install: idna 3.21 and semver 7.8.6. No package imports on host.")


if __name__ == "__main__":
    main()
