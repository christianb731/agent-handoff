"""Structured handoff records and the concise prompts built from them.

The record is the only context passed between providers: no transcripts. Detailed knowledge
stays in the project's own docs, referenced by path.
"""
import json

from . import store

# Final-answer schema enforced by `codex exec --output-schema` and `claude -p --json-schema`.
# Strict form (all properties required, no extras) so both CLIs accept it.
_STR_LIST = {"type": "array", "items": {"type": "string"}}
FINAL_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status", "summary", "completed_work", "verified_findings", "failed_approaches",
                 "tests", "relevant_files", "outstanding_issues", "next_action", "commits"],
    "properties": {
        "status": {"type": "string", "enum": ["completed", "checkpointed", "blocked", "failed"]},
        "summary": {"type": "string"},
        "completed_work": _STR_LIST,
        "verified_findings": _STR_LIST,
        "failed_approaches": _STR_LIST,
        "tests": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["command", "result", "details"],
            "properties": {"command": {"type": "string"},
                           "result": {"type": "string", "enum": ["passed", "failed", "skipped", "not_run"]},
                           "details": {"type": "string"}}}},
        "relevant_files": _STR_LIST,
        "outstanding_issues": _STR_LIST,
        "next_action": {"type": "string"},
        "commits": _STR_LIST,
    },
}

RECORD_FIELDS = ("task_id", "objective", "status", "summary", "completed_work", "verified_findings",
                 "failed_approaches", "tests", "relevant_files", "outstanding_issues", "next_action",
                 "commits")


def validate_structured(data, schema=FINAL_SCHEMA, path="result"):
    """Check the object, array, string and enum constraints used by FINAL_SCHEMA."""
    kind = schema["type"]
    expected = {"object": dict, "array": list, "string": str}[kind]
    if not isinstance(data, expected):
        return [f"{path} must be {kind}"]
    problems = []
    if kind == "object":
        properties = schema["properties"]
        problems.extend(f"missing {path}.{key}" for key in schema["required"] if key not in data)
        for key, value in data.items():
            if key in properties:
                problems.extend(validate_structured(value, properties[key], f"{path}.{key}"))
            elif not schema["additionalProperties"]:
                problems.append(f"unexpected {path}.{key}")
    elif kind == "array":
        for index, value in enumerate(data):
            problems.extend(validate_structured(value, schema["items"], f"{path}[{index}]"))
    elif "enum" in schema and data not in schema["enum"]:
        problems.append(f"invalid {path} {data!r}")
    return problems


def build(task, provider, result, git, resources, source, log_dir, status_override=None):
    s = result.get("structured") or {}
    rec = {
        "version": 1,
        "written_at": store.now_iso(),
        "provider": provider,
        "source": source,  # "provider" = provider's own final JSON; "reconstructed" = orchestrator from git/logs
        "task_id": task["id"],
        "objective": task["objective"],
        "status": status_override or s.get("status") or "checkpointed",
        "summary": s.get("summary") or "",
        "completed_work": s.get("completed_work") or [],
        "verified_findings": s.get("verified_findings") or [],
        "failed_approaches": s.get("failed_approaches") or [],
        "tests": s.get("tests") or [],
        "relevant_files": s.get("relevant_files") or task.get("files", []),
        "outstanding_issues": s.get("outstanding_issues") or [],
        "next_action": s.get("next_action") or "",
        "commits": s.get("commits") or [],
        "git": git,
        "resources": resources,
        "run": {"outcome": result.get("outcome"), "session_id": result.get("session_id"),
                "duration_s": result.get("duration_s"), "log_dir": log_dir},
    }
    if source == "reconstructed":
        rec["summary"] = rec["summary"] or (
            f"Run ended with outcome '{result.get('outcome')}' before a final report. Nothing in the "
            f"working tree has been verified by this run.")
        rec["outstanding_issues"] = rec["outstanding_issues"] + [
            "Unverified: inspect uncommitted changes listed under git.dirty before building on them."]
        if result.get("final_text"):
            rec["last_message_excerpt"] = result["final_text"][-600:]
    return rec


def load(paths, log):
    rec = store.read_json_recover(paths.record, None, log)
    if rec is not None and (not isinstance(rec, dict) or "task_id" not in rec):
        log("corrupt_record", path=paths.record, detail="missing task_id; ignored")
        return None
    return rec


def save(paths, rec):
    store.write_json(paths.record, rec)
    store.append_jsonl(paths.history, rec)


# ---------------- prompts ----------------

def _bullets(items, limit=12):
    items = [str(i) for i in (items or []) if str(i).strip()]
    extra = len(items) - limit
    lines = [f"- {i[:400]}" for i in items[:limit]]
    if extra > 0:
        lines.append(f"- (+{extra} more in .handoff/handoff.json)")
    return "\n".join(lines)


def _record_block(rec):
    if not rec:
        return "No previous handoff record."
    g = rec.get("git") or {}
    lines = [f"From {rec.get('provider')} at {rec.get('written_at')} ({rec.get('source')}), status {rec.get('status')}."]
    for key, title in (("summary", "Summary"), ("next_action", "Next action")):
        if rec.get(key):
            lines.append(f"{title}: {rec[key]}")
    for key, title in (("completed_work", "Completed"), ("verified_findings", "Verified findings"),
                       ("failed_approaches", "Failed approaches (do not repeat)"),
                       ("outstanding_issues", "Outstanding issues"), ("relevant_files", "Relevant files")):
        if rec.get(key):
            lines.append(f"{title}:\n{_bullets(rec[key])}")
    if rec.get("tests"):
        lines.append("Tests:\n" + _bullets([f"{t.get('command')}: {t.get('result')} {t.get('details', '')}".strip()
                                             for t in rec["tests"]]))
    if (rec.get("run") or {}).get("commits"):
        lines.append("Commits made in that run:\n" + _bullets(rec["run"]["commits"]))
    if g.get("head"):
        lines.append(f"Recorded at commit {g['head'][:10]} with {g.get('dirty_count', 0)} uncommitted paths.")
    if rec.get("last_message_excerpt"):
        lines.append(f"Last message before interruption (unverified):\n{rec['last_message_excerpt']}")
    return "\n".join(lines)


def _git_block(git, commits_since):
    if not git.get("is_repo"):
        return "Not a Git repository."
    lines = [f"Branch {git.get('branch')} at {str(git.get('head'))[:10]}, upstream {git.get('upstream') or 'none'}"
             + (f", ahead {git.get('ahead')} / behind {git.get('behind')}" if git.get('upstream') else "") + "."]
    if git.get("dirty"):
        lines.append(f"Uncommitted ({git['dirty_count']} paths; preserve them, they may be unfinished work):\n"
                     + "\n".join(f"  {d}" for d in git["dirty"][:25]))
        if git.get("diff_stat"):
            lines.append(f"Diff vs HEAD: {git['diff_stat']}")
    else:
        lines.append("Working tree clean.")
    if commits_since:
        lines.append("Commits since the last record or your last turn:\n" + "\n".join(f"  {c}" for c in commits_since))
    if git.get("ahead"):
        lines.append(f"{git['ahead']} local commit(s) are not pushed. Push them per the project's rules once verified.")
    return "\n".join(lines)


def _resource_block(resources):
    if not resources:
        return ""
    lines = []
    for name, info in resources.items():
        if not info:
            lines.append(f"- {name}: free")
            continue
        lines.append(f"- {name}: owner {info.get('owner')}, task {info.get('task')}, note {info.get('note')!r}"
                     + (f", state at park: {json.dumps(info.get('state'))[:600]}" if info.get("state") else ""))
    return ("Exclusive resources (acquire before use with `handoff lock acquire NAME --note ...`, release with "
            "`handoff lock release NAME --note '<state>'`; a parked lock's previous owner has stopped):\n" + "\n".join(lines))


def build_prompt(task, rec, git, commits_since, resources, cfg, *, provider, resuming, usage_note="", operator_note=""):
    docs = cfg.get("context_docs") or []
    parts = []
    if resuming:
        parts.append(f"Resuming task {task['id']} in your earlier session. Another provider may have worked on this "
                     f"repository since your last turn. Reconcile with the current state below before continuing; "
                     f"the repository, not your memory of it, is authoritative.")
    else:
        parts.append("You are continuing development of this repository. Follow AGENTS.md (and any CLAUDE.md) and the "
                     "project's existing rules for testing, commits and pushes. You may be picking up work another "
                     "assistant started; use the handoff record and the repository instead of redoing finished work.")
    parts.append(f"## Task {task['id']} ({task['capability']}, priority {task['priority']})\n{task['objective']}")
    if task.get("acceptance"):
        parts.append("Acceptance criteria:\n" + _bullets(task["acceptance"]))
    if task.get("tests"):
        parts.append("Required tests:\n" + _bullets(task["tests"]))
    if task.get("files"):
        parts.append("Relevant files:\n" + _bullets(task["files"]))
    if task.get("notes"):
        parts.append(f"Notes: {task['notes']}")
    if task.get("do_not_repeat"):
        parts.append("Already tried and failed or disproven; do not repeat without new evidence:\n" + _bullets(task["do_not_repeat"], 20))
    if docs:
        parts.append("Project knowledge lives in these files; read only what the task needs:\n" + _bullets(docs))
    if not resuming or (rec and rec.get("provider") != provider):
        parts.append("## Latest handoff record\n" + _record_block(rec if rec and rec.get("task_id") == task["id"] else rec))
    parts.append("## Repository state now\n" + _git_block(git, commits_since))
    res = _resource_block(resources)
    if res:
        parts.append(res)
    if operator_note:
        parts.append(f"## Operator terminal\n{operator_note}")
    if usage_note:
        parts.append(f"## Usage\n{usage_note}")
    parts.append(
        "## Rules for this run\n"
        "- You are the only assistant allowed to modify this repository right now.\n"
        "- Work in bounded steps. Stop at a safe checkpoint rather than leaving large half-finished changes.\n"
        "- Commit verified milestones according to the project's rules. Never force-push, rewrite history or discard changes you did not make.\n"
        "- Report only what you actually verified. Put guesses in outstanding_issues, not verified_findings.\n"
        "- End with the required JSON object: status is 'completed' only when every acceptance criterion is met and verified; "
        "'checkpointed' when work remains (set next_action precisely); 'blocked' when you need a human or missing prerequisite; "
        "'failed' when the objective cannot be achieved as specified. List failed approaches so they are not repeated.")
    return "\n\n".join(parts) + "\n"
