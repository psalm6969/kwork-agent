"""Build only from two trusted files, then exercise the actual agency executor."""
from io import BytesIO
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

from .project_container import ContainerProject, wsl_cli
from .project_trials import CASES
from .project_flow import check_result
from .project_runtime import unpack


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "agency-executor:local"


def context(cache=None):
    data = BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", format=tarfile.USTAR_FORMAT) as tar:
        for name in ("Dockerfile", "packages.py"):
            source = ROOT / "containers/executor" / name
            if source.resolve() != source or not source.is_file():
                raise ValueError("Unexpected build input")
            tar.add(source, arcname=name, recursive=False)
        if cache is not None:
            from containers.executor.packages import PACKAGES
            for url, algorithm, expected in PACKAGES:
                name = url.rsplit("/", 1)[1]
                path = cache / name
                if path.resolve() != path or path.stat().st_size > 1_000_000:
                    raise ValueError("Invalid dependency path")
                content = path.read_bytes()
                if hashlib.new(algorithm, content).hexdigest() != expected:
                    raise ValueError("Dependency digest mismatch")
                info = tarfile.TarInfo("wheels/" + name)
                info.size = len(content)
                tar.addfile(info, BytesIO(content))
    return data.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline-cache", type=Path)
    cache = parser.parse_args().offline_cache
    cli = wsl_cli()
    info = json.loads(subprocess.check_output(cli+["info","--format","{{json .}}"],timeout=30))
    if ("name=rootless" not in info["SecurityOptions"] or info["CgroupVersion"] != "2"
            or info["CgroupDriver"] != "systemd"):
        raise RuntimeError("Expected rootless Docker with systemd cgroup v2")
    flags = ["--network=none", "--build-arg", "SOURCE=localdeps"] if cache else ["--pull"]
    subprocess.run(cli+["build", *flags, "-t",IMAGE,"-"], input=context(cache), check=True, timeout=1200)
    image = subprocess.check_output(cli+["image","inspect","--format","{{.Id}}",IMAGE],timeout=30).decode().strip()
    engine = ContainerProject(image, wsl=True)
    project = {
        "package.json":json.dumps({"name":"probe","private":True,"scripts":{"build":"node build.js","test":"node --test test.js"}}),
        "src/index.js":"module.exports = require('semver').valid('1.2.3');",
        "build.js":"require('fs').copyFileSync('src/index.js','dist.js');",
        "test.js":"require('node:assert/strict').equal(require('./dist.js'),'1.2.3');",
        "verify.py":"""import idna,os,socket
from pathlib import Path
assert idna.encode('test.example') == b'test.example'
assert not any(Path(p).exists() for p in ('/mnt/c','/mnt/g','/var/run/docker.sock','/work/.env'))
assert not any(k in os.environ for k in ('USERPROFILE','TELEGRAM_BOT_TOKEN','CODEX_HOME'))
assert os.getuid()==65534
print('package-check-ok')
""",
    }
    command = """python -m pip install --no-index --no-deps --target vendor /wheels/*.whl
python verify.py
npm install --offline --ignore-scripts /wheels/*.tgz
npm run build
npm test"""
    run = engine.run_command(project, ["sh","-ec",command])
    if run.code or "package-check-ok" not in run.out:
        raise RuntimeError(f"Container smoke failed {run.code}: {run.err[-500:]}")
    for label,(_,_,cases) in CASES.items():
        tree = unpack((ROOT/"state/stage5-trials/orders"/label/"output/project.zip").read_bytes())
        for argv,stdin,expected in cases():
            if not check_result(engine.run_command(tree,argv,stdin),expected):
                raise RuntimeError(label+" verification failed")
    print("PASS: packages, npm build/test, 13 archived checks; local image ID",image)


if __name__ == "__main__":
    main()
