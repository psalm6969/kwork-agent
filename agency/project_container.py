"""Opt-in Linux execution. Only a trusted local caller may choose an image."""
import json
import asyncio
from contextvars import ContextVar
from threading import Event
import os
from pathlib import Path
import re
import subprocess
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from .project_runtime import Run, validate
from .wasm import Buffer, GuestError
_cancel = ContextVar("container_stop", default=None)


async def run_checked(runtime, tree, argv, stdin, guard):
    guard()
    signal = Event()
    token = _cancel.set(signal)
    try:
        task = asyncio.create_task(asyncio.to_thread(runtime.run_command, tree, argv, stdin))
    finally:
        _cancel.reset(token)
    try:
        while not task.done():
            guard()
            await asyncio.wait({task}, timeout=.2)
        guard()
        return task.result()
    finally:
        if not task.done():
            signal.set()
            await asyncio.gather(task,return_exceptions=True)

# Runs inside the disposable container. No host directory or daemon socket is mounted.
_BOOT = """
import json,os,sys
from pathlib import Path
# Fail closed if a rootless daemon silently ignored a requested cgroup limit.
cg = Path('/sys/fs/cgroup')
quota,period = (cg/'cpu.max').read_text().split()
if (int((cg/'memory.max').read_text()) > 384*1024**2 or
    int((cg/'pids.max').read_text()) > 48 or int(quota) > int(period)
    or os.getuid() != 65534 or set(os.listdir('/sys/class/net')) != {'lo'}):
    sys.exit(125)
tree,args,data=json.loads(sys.stdin.buffer.readline())
for name,value in tree.items():
    p=Path(name)
    p.parent.mkdir(parents=True,exist_ok=True)
    import base64
    p.write_bytes(base64.b64decode(value) if name.endswith((".png",".jpg",".jpeg")) else value.encode())
if data is not None:
    Path('/tmp/input').write_bytes(data.encode())
    with open('/tmp/input','rb') as stream:
        os.dup2(stream.fileno(),0)
os.execvpe(args[0],args,{'HOME':'/tmp','PATH':'/usr/local/bin:/usr/bin:/bin',
    'PYTHONPATH':'/work:/work/vendor','PIP_NO_INDEX':'1','PIP_DISABLE_PIP_VERSION_CHECK':'1',
    'npm_config_offline':'true','npm_config_audit':'false','npm_config_fund':'false'})
"""


def wsl_cli():
    # Dedicated Ubuntu instance, first non-root user. Never forward the Windows Docker context.
    return [str(Path(os.environ["SystemRoot"]) / "System32/wsl.exe"),
            "--distribution", "Ubuntu-24.04", "--cd", "/", "--exec",
            "/usr/bin/docker", "--host", "unix:///run/user/1000/docker.sock"]


IMAGE = "sha256:95689796ad45b7b23fe07d9d4aef5f91be88c450df1c3ee73eaf290e5910d5a9"


def ready_wsl_cli():
    # WSL can shut down between model calls. Retry only a read, never docker run.
    cli = wsl_cli()
    deadline = monotonic() + 45
    while (remaining := deadline - monotonic()) > 0:
        if _cancel.get() and _cancel.get().is_set():
            raise GuestError("Container stopped")
        try:
            probe = subprocess.run([*cli, "info", "--format", "{{json .SecurityOptions}}"],
                                   timeout=min(remaining,2) if _cancel.get() else remaining, capture_output=True)
        except subprocess.TimeoutExpired:
            if _cancel.get():
                continue
            break
        if probe.returncode == 0:
            options = json.loads(probe.stdout)
            if not isinstance(options, list) or "name=rootless" not in options:
                raise GuestError("Expected rootless Docker")
            return cli
        sleep(0.5)
    raise GuestError("Rootless Docker socket unavailable")


def image_ready():
    try:
        result = subprocess.run([*ready_wsl_cli(), "image", "inspect", "--format", "{{.Id}}", IMAGE],
                                timeout=45, capture_output=True)
        return result.returncode == 0 and result.stdout.strip() == IMAGE.encode()
    except (GuestError, KeyError, OSError, ValueError, subprocess.TimeoutExpired):
        return False


class ContainerProject:
    def __init__(self, image, *, wsl=False):
        self.wsl = wsl
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise GuestError("Explicit local image ID required")
        self.image = image
        self.tools = ("Linux container " + image + ". Run python, node or sh -ec commands in /work. "
                      "Each starts fresh; no network. Install /wheels/idna-3.21-py3-none-any.whl via pip -t vendor "
                      "or npm install --offline --ignore-scripts /wheels/semver-7.8.6.tgz and test in the same shell. "
                      "Only edits returned through the file protocol persist.")

    def run_command(self, tree, argv, stdin=""):
        if not argv or argv[0] not in {"python", "node", "npm", "sh"} or len(json.dumps(argv)) > 4096:
            raise GuestError("Invalid container command")
        if len(stdin.encode()) > 256000:
            raise GuestError("Input too large")
        payload = json.dumps([validate(tree), argv, stdin]).encode()
        cli, args, env, name = self.command()
        return self.execute(cli, args, env, name, payload)

    def command(self):
        name = "agency-test-" + uuid4().hex
        # Fixed local transport, never inherit DOCKER_HOST or the caller's current context.
        endpoint = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
        cli = ready_wsl_cli() if self.wsl else ["docker", "--host", endpoint]
        env = {k: v for k,v in os.environ.items() if k.lower() in {"path","systemroot","windir","temp","tmp"}}
        args = cli + ["run", "--pull=never", "--rm", "-i", "--name", name, "--network=none",
                      "--read-only", "--log-driver=none", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                      "--user=65534:65534", "--pids-limit=48", "--memory=384m", "--memory-swap=384m", "--cpus=1",
                      "--tmpfs=/work:rw,nosuid,nodev,size=64m,mode=1777",
                      "--tmpfs=/tmp:rw,nosuid,nodev,size=32m,mode=1777",
                      "--workdir=/work", "--entrypoint=/usr/local/bin/python",
                      self.image, "-I", "-S", "-c", _BOOT]
        return cli, args, env, name

    @staticmethod
    def execute(cli, args, env, name, payload):
        signal = _cancel.get()
        if signal and signal.is_set():
            raise GuestError("Container stopped")
        out, err = Buffer(65536), Buffer(8192)

        def collect(pipe, sink):
            with pipe:
                for chunk in iter(lambda: pipe.read(8192), b""):
                    sink.write(chunk)

        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env) as proc:
            def feed():
                try:
                    with proc.stdin:
                        proc.stdin.write(payload)
                except BrokenPipeError:
                    pass
            threads = [Thread(target=collect, args=(proc.stdout, out)),
                       Thread(target=collect, args=(proc.stderr, err)), Thread(target=feed)]
            for t in threads:
                t.start()
            try:
                deadline = monotonic()+40
                while proc.poll() is None:
                    if monotonic() > deadline or signal and signal.is_set():
                        raise subprocess.TimeoutExpired(args,40)
                    sleep(.1)
            except subprocess.TimeoutExpired:
                proc.kill()
                subprocess.run(cli + ["rm", "-f", name], timeout=10, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raise GuestError("Container timeout") from None
            finally:
                for t in threads:
                    t.join(timeout=2)
            if proc.returncode == 125 or out.overflow or err.overflow or any(t.is_alive() for t in threads):
                return Run(125, "", "Container unavailable or output limit")
            return Run(proc.returncode, out.data.decode("utf8","replace"), err.data.decode("utf8","replace"))
