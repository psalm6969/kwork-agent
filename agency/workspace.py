"""In-memory project snapshots. Commands never run on the host."""
from . import web_qa
from .project_container import ContainerProject, IMAGE, run_checked
from .project_runtime import edit, validate
from .wasm import GuestError


async def perform(runtime, tree, action, guard):
    if type(runtime) is not ContainerProject or runtime.image != IMAGE or not runtime.wsl:
        raise GuestError("Pinned WSL executor required")
    guard()
    candidate = edit(tree, action["edits"]) if action["edits"] else validate(tree)
    outputs = []
    if len(action["commands"]) > 16 or len(action.get("cases", [])) > 8:
        raise GuestError("Split this tool batch")
    for command in action["commands"]:
        guard()
        run = await run_checked(runtime,candidate,command["argv"],command["stdin"],guard)
        outputs.append({"exit":run.code, "out":run.out[:3000], "err":run.err[-3000:]})
        if run.code:
            break
    screenshots = 0
    if action.get("cases"):
        guard()
        screenshots = len(await web_qa.inspect(runtime, candidate, action["cases"], guard))
    guard()
    return candidate, {"commands":outputs,"screenshots":screenshots}
