"""Release evidence is local, version-bound and never inferred from sandbox traffic."""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def version():
    paths = sorted((ROOT / "agency").glob("*.py"))
    paths += sorted((ROOT / "skills").glob("*/SKILL.md"))
    paths += [ROOT / "stage0_kwork_read.py", ROOT / "requirements.txt"]
    result = hashlib.sha256()
    for path in paths:
        result.update(path.relative_to(ROOT).as_posix().encode())
        result.update(b"\0")
        result.update(path.read_bytes())
    return result.hexdigest()


BROWSER_READS = frozenset({"scan", "scan_paginated", "detail", "history", "list_orders", "inbox",
                           "inbox_previews", "read_order", "read_conversation"})
BROWSER_WRITES = frozenset({"submit", "send_order_message", "download_order_attachment",
                            "upload_order_file", "deliver_order_file"})


def record_kwork_acceptance(store, operations, receipt):
    """Persist observed browser receipts, independent of the platform's terms."""
    if store.simulation:
        return
    if not receipt or not set(operations) <= BROWSER_WRITES:
        raise ValueError("Некорректное доказательство технической приёмки")
    import json

    current = version()
    with store.connection(immediate=True) as db:
        previous = store._settings(db)["release"]
        release = dict(previous)
        release["version"] = current
        caps = dict(previous.get("capabilities", {})) if previous.get("version") == current else {}
        proofs = dict(previous.get("live_receipts", {})) if previous.get("version") == current else {}
        caps["kwork"] = sorted(set(caps.get("kwork", [])) | set(operations))
        receipts = dict(proofs.get("kwork", {}))
        receipts.update(dict.fromkeys(operations, receipt))
        proofs["kwork"] = receipts
        release["capabilities"], release["live_receipts"] = caps, proofs
        db.execute("UPDATE settings SET value=? WHERE key='release'", (json.dumps(release, ensure_ascii=False),))


def permits_kwork(store, stop_file, *, modes, writes=False, acceptance=()):
    def permits(operation):
        settings = store.settings()
        return (not stop_file.exists() and settings["mode"] in modes
                and not any(settings[key] for key in ("halted", "paused", "draining"))
                and (operation in BROWSER_READS or (writes and operation in BROWSER_WRITES
                     and settings["mode"] in {"semi_auto", "full_auto"} and settings["mvp_verified"])
                     or operation in acceptance and operation in BROWSER_WRITES and settings["mode"] == "semi_auto"))
    return permits
