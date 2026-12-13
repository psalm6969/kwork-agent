"""Opt-in Linux execution. Only a trusted local caller may choose an image."""
import json
import os
import re
import subprocess
from threading import Thread
from uuid import uuid4

from .project_runtime import Run, validate
from .wasm import Buffer, GuestError

# Runs inside the disposable container. No host directory or daemon socket is mounted.
_BOOT = """
import json,os,sys
from pathlib import Path
tree,args,data=json.load(sys.stdin)
for name,value in tree.items():
    p=Path(name)
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_bytes(value.encode())
Path('/tmp/input').write_bytes(data.encode())
with open('/tmp/input','rb') as stream:
    os.dup2(stream.fileno(),0)
os.execvpe(args[0],args,{'HOME':'/tmp','PATH':'/usr/local/bin:/usr/bin:/bin',
    'PYTHONPATH':'/work:/work/vendor','PIP_NO_INDEX':'1','PIP_DISABLE_PIP_VERSION_CHECK':'1'})
"""


class ContainerProject:
    def __init__(self, image):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise GuestError("Explicit local image ID required")
        self.image = image
        self.tools = ("Linux container " + image + ". Run python, node or sh -ec commands in /work. "
                      "Each starts fresh; no network. Use offline dependencies in /wheels or bundled vendor. "
                      "Only edits returned through the file protocol persist.")

    def run_command(self, tree, argv, stdin=""):
        if not argv or argv[0] not in {"python", "node", "sh"} or len(json.dumps(argv)) > 4096:
            raise GuestError("Invalid container command")
        if len(stdin.encode()) > 256000:
            raise GuestError("Input too large")
        payload = json.dumps([validate(tree), argv, stdin]).encode()
        name = "agency-test-" + uuid4().hex
        # Fixed local transport, never inherit DOCKER_HOST or the caller's current context.
        endpoint = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
        cli = ["docker", "--host", endpoint]
        env = {k: v for k,v in os.environ.items() if k.lower() in {"path","systemroot","windir","temp","tmp"}}
        args = cli + ["run", "--pull=never", "--rm", "-i", "--name", name, "--network=none",
                      "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
                      "--user=65534:65534", "--pids-limit=48", "--memory=384m", "--cpus=1",
                      "--tmpfs=/work:rw,nosuid,nodev,size=64m,mode=1777",
                      "--tmpfs=/tmp:rw,nosuid,nodev,size=32m,mode=1777",
                      "--workdir=/work", "--entrypoint=/usr/local/bin/python",
                      self.image, "-I", "-S", "-c", _BOOT]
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
                proc.wait(timeout=40)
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
