"""Persistent task queue shared by all providers (.handoff/tasks.json)."""
from . import store

STATUSES = ("pending", "active", "checkpointed", "completed", "blocked", "failed")
CAPABILITIES = ("research", "development", "routine")
RUNNABLE = ("active", "checkpointed", "pending")


class TaskError(Exception):
    pass


class TaskQueue:
    def __init__(self, path, log=None):
        self.path = path
        self.log = log
        self.data = store.read_json_recover(path, {"next_id": 1, "tasks": []}, log)
        self.data.setdefault("next_id", 1)
        self.data.setdefault("tasks", [])

    def save(self):
        store.write_json(self.path, self.data)

    @property
    def tasks(self):
        return self.data["tasks"]

    def get(self, task_id):
        for t in self.tasks:
            if t["id"] == task_id:
                return t
        raise TaskError(f"unknown task {task_id}")

    def add(self, objective, priority=3, depends_on=(), capability="development", files=(),
            acceptance=(), tests=(), notes=""):
        if capability not in CAPABILITIES:
            raise TaskError(f"capability must be one of {CAPABILITIES}")
        for dep in depends_on:
            self.get(dep)
        tid = f"T{self.data['next_id']}"
        self.data["next_id"] += 1
        ts = store.now_iso()
        task = {
            "id": tid, "objective": objective, "priority": int(priority),
            "depends_on": list(depends_on), "capability": capability,
            "files": list(files), "acceptance": list(acceptance), "tests": list(tests),
            "notes": notes, "status": "pending", "assigned_provider": None,
            "checkpoint": None, "sessions": {}, "attempts": 0, "failures": [],
            "do_not_repeat": [], "created_at": ts, "updated_at": ts,
        }
        self.tasks.append(task)
        self.save()
        return task

    def update(self, task_id, **fields):
        task = self.get(task_id)
        if "status" in fields and fields["status"] not in STATUSES:
            raise TaskError(f"status must be one of {STATUSES}")
        task.update(fields)
        task["updated_at"] = store.now_iso()
        self.save()
        return task

    def deps_done(self, task):
        done = {t["id"] for t in self.tasks if t["status"] == "completed"}
        return all(d in done for d in task.get("depends_on", []))

    def next(self, task_id=None):
        """In-progress work first (active/checkpointed), then pending by priority (1 = highest)."""
        if task_id:
            task = self.get(task_id)
            if task["status"] not in RUNNABLE:
                raise TaskError(f"{task_id} is {task['status']}; reopen it with `handoff task set {task_id} status=pending`")
            return task
        candidates = [t for t in self.tasks if t["status"] in RUNNABLE and self.deps_done(t)]
        if not candidates:
            return None
        order = {"active": 0, "checkpointed": 0, "pending": 1}
        candidates.sort(key=lambda t: (order[t["status"]], t["priority"], int(t["id"][1:])))
        return candidates[0]

    def record_failure(self, task_id, provider, kind, detail, max_attempts):
        task = self.get(task_id)
        task["failures"].append({"at": store.now_iso(), "provider": provider, "kind": kind,
                                 "detail": (detail or "")[:500]})
        task["failures"] = task["failures"][-20:]
        if kind not in ("usage_limit", "transient", "auth", "interrupted"):
            task["attempts"] = task.get("attempts", 0) + 1
        if task["attempts"] >= max_attempts:
            task["status"] = "failed"
        task["updated_at"] = store.now_iso()
        self.save()
        return task

    def add_do_not_repeat(self, task_id, items):
        task = self.get(task_id)
        known = set(task["do_not_repeat"])
        for item in items or []:
            item = item.strip()
            if item and item not in known:
                task["do_not_repeat"].append(item[:300])
                known.add(item)
        task["do_not_repeat"] = task["do_not_repeat"][-30:]
        self.save()


def summary_line(t):
    deps = f" deps={','.join(t['depends_on'])}" if t.get("depends_on") else ""
    who = f" [{t['assigned_provider']}]" if t.get("assigned_provider") else ""
    return f"{t['id']:>4} p{t['priority']} {t['status']:<12} {t['capability']:<11}{who}{deps} {t['objective'][:70]}"
