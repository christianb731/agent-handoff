"""Exclusive named resource locks (e.g. a live game session).

Agents call `handoff lock acquire NAME` / `handoff lock release NAME`. The orchestrator sets
HANDOFF_PROVIDER and HANDOFF_TASK in the provider's environment, so ownership is automatic.
When a provider run ends while it still holds a lock, the orchestrator *parks* the lock: the
provider process has exited and can no longer issue commands, so the next owner may take it.
A lock that names a live `pid` (a detached deterministic experiment) is never parked.
"""
import json
import os

from . import store


class LockError(Exception):
    pass


def _path(paths, name):
    if not name.replace("-", "").replace("_", "").isalnum():
        raise LockError("lock names may contain only letters, digits, '-' and '_'")
    return os.path.join(paths.locks, f"{name}.json")


def read(paths, name):
    try:
        return store.read_json(_path(paths, name))
    except ValueError:
        return {"owner": "corrupt", "note": "lock file is corrupt; inspect and release with --force"}


def list_all(paths):
    out = {}
    if os.path.isdir(paths.locks):
        for fn in sorted(os.listdir(paths.locks)):
            if fn.endswith(".json"):
                out[fn[:-5]] = read(paths, fn[:-5])
    return out


def acquire(paths, name, owner, task=None, note="", pid=None):
    os.makedirs(paths.locks, exist_ok=True)
    path = _path(paths, name)
    info = {"owner": owner, "task": task, "note": note, "pid": pid, "acquired_at": store.now_iso()}
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        with os.fdopen(fd, "w") as fh:
            json.dump(info, fh)
        return info
    except FileExistsError:
        cur = read(paths, name) or {}
        if cur.get("owner") == owner:
            cur.update({k: v for k, v in info.items() if v not in (None, "")})
            store.write_json(path, cur)
            return cur
        if cur.get("owner") == "parked":
            info["previous"] = {k: cur.get(k) for k in ("parked_from", "note", "state", "parked_at")}
            store.write_json(path, info)
            return info
        raise LockError(f"lock {name!r} is held by {cur.get('owner')} (task {cur.get('task')}, "
                        f"since {cur.get('acquired_at')}, note: {cur.get('note')!r})")


def release(paths, name, owner, note="", force=False):
    cur = read(paths, name)
    if cur is None:
        return None
    if not force and cur.get("owner") not in (owner, "parked"):
        raise LockError(f"lock {name!r} is held by {cur.get('owner')}, not {owner}; use --force only if that owner is gone")
    os.unlink(_path(paths, name))
    cur["released_note"] = note
    return cur


def park(paths, name, from_owner, state=None):
    """Mark a lock transferable after its owner stopped. Returns (parked, info)."""
    cur = read(paths, name) or {}
    if cur.get("pid") and store.pid_alive(cur["pid"]):
        return False, cur
    cur.update({"owner": "parked", "parked_from": from_owner, "parked_at": store.now_iso(),
                "state": state, "pid": None})
    store.write_json(_path(paths, name), cur)
    return True, cur
