"""Command-line interface: `handoff <command>`. Run `handoff -h` for help."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

from . import config as C, gitstate, locks, providers, record, store, terminals, usage as U
from .orchestrator import Orchestrator
from .tasks import TaskError, TaskQueue, summary_line, CAPABILITIES, STATUSES

CLAUDE_MD = """@AGENTS.md

<!-- Shared project instructions live in AGENTS.md (read by Codex and imported above for Claude Code).
     Add only Claude-specific notes below; never copy project knowledge here. -->
"""


def find_repo(path):
    p = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else os.path.abspath(path)


def cmd_init(args, cfg, paths):
    os.makedirs(paths.run, exist_ok=True)
    created = []
    if not os.path.exists(paths.config):
        store.write_json(paths.config, {"context_docs": [d for d in ("README.md", "docs/HANDOFF.md", "docs/ARCHITECTURE.md")
                                                         if os.path.exists(os.path.join(paths.repo, d))]})
        created.append(paths.config)
    if not os.path.exists(paths.tasks):
        TaskQueue(paths.tasks).save()
        created.append(paths.tasks)
    gi = os.path.join(paths.root, ".gitignore")
    if not os.path.exists(gi):
        with open(gi, "w") as fh:
            fh.write("# Machine-local runtime state, logs, locks and the latest handoff record.\n"
                     "# tasks.json and config.json may be committed if the queue should travel with the repo.\n"
                     "run/\nhandoff.json\n")
        created.append(gi)
    agents = os.path.join(paths.repo, "AGENTS.md")
    claude = os.path.join(paths.repo, "CLAUDE.md")
    if os.path.exists(agents) and not os.path.exists(claude):
        with open(claude, "w") as fh:
            fh.write(CLAUDE_MD)
        created.append(claude)
    elif os.path.exists(claude) and "@AGENTS.md" not in open(claude).read():
        print("note: CLAUDE.md exists without '@AGENTS.md'. Add that line at the top so Claude Code reads the shared instructions.")
    elif not os.path.exists(agents):
        print("note: no AGENTS.md. Create it as the single shared instruction file, then rerun `handoff init`.")
    for c in created:
        print(f"created {os.path.relpath(c, paths.repo)}")
    print("next: `handoff doctor`, then `handoff task add \"...\"` and `handoff run --dry-run`.")
    return 0


def check(ok, label, detail="", hint=""):
    mark = {True: "ok  ", False: "FAIL", None: "warn"}[ok]
    print(f"[{mark}] {label}" + (f": {detail}" if detail else ""))
    if hint and ok is not True:
        print(f"       -> {hint}")
    return ok is not False


def cmd_doctor(args, cfg, paths, problems):
    good = True
    good &= check(not problems, "config", "; ".join(problems) or os.path.relpath(paths.config, paths.repo),
                  "fix .handoff/config.json")
    git = gitstate.snapshot(paths.repo)
    good &= check(git.get("is_repo"), "git repository", f"{git.get('branch')} @ {str(git.get('head'))[:10]}",
                  "run handoff inside a Git repository")
    if git.get("is_repo"):
        check(True if git.get("upstream") else None, "upstream", git.get("upstream") or "none",
              "pushes and remote verification need an upstream branch")
        ign = subprocess.run(["git", "-C", paths.repo, "check-ignore", "-q", ".handoff/run/x"]).returncode == 0
        check(True if ign else None, ".handoff/run ignored by git", "", "run `handoff init` to add .handoff/.gitignore")
    agents = os.path.exists(os.path.join(paths.repo, "AGENTS.md"))
    check(True if agents else None, "AGENTS.md (shared instructions)", "", "create AGENTS.md")
    cl = os.path.join(paths.repo, "CLAUDE.md")
    if os.path.exists(cl):
        check(True if "@AGENTS.md" in open(cl).read() else None, "CLAUDE.md imports AGENTS.md", "",
              "add '@AGENTS.md' as the first line of CLAUDE.md")
    else:
        check(None, "CLAUDE.md", "missing", "run `handoff init` to create a one-line import of AGENTS.md")
    leaked = [v for v in providers.API_KEY_VARS if v in os.environ]
    check(True if not leaked else None, "API key environment", ", ".join(leaked) or "none set",
          "these are removed from provider processes (scrub_api_key_env) so subscriptions are used, not paid API")
    for name in (cfg["primary"], cfg["secondary"]):
        p = providers.get(cfg, name)
        found = shutil.which(p.binary)
        good &= check(bool(found), f"{name} binary", f"{found} {p.version() if found else ''}".strip(),
                      f"install {p.binary} or set providers.{name}.binary")
        if not found:
            continue
        env = providers.child_env(cfg, name, None)
        ok, detail = p.auth_check(env)
        good &= check(ok, f"{name} auth", detail, "log in interactively with the provider's own CLI")
    try:
        u = providers.get(cfg, "codex").read_usage(providers.child_env(cfg, "codex", None)) if "codex" in cfg["providers"] else None
        if u:
            check(not u.get("error"), "codex usage (App Server account/rateLimits/read)", U.describe(u),
                  "upgrade codex; `codex app-server generate-json-schema` must list account/rateLimits/read")
            if u.get("extra", {}).get("credits_present"):
                check(None, "codex credits", "account has credits; handoff switches at thresholds before they would be needed")
    except Exception as exc:  # diagnostics must not crash
        check(False, "codex usage", repr(exc))
    state = store.read_json_recover(paths.state, {}, None) or {}
    cu = (state.get("usage") or {}).get("claude")
    if args.probe:
        cu = providers.get(cfg, "claude").read_usage(providers.child_env(cfg, "claude", None))
        state.setdefault("usage", {})["claude"] = cu
        store.write_json(paths.state, state)
    check(True if cu and cu.get("windows") else None, "claude usage (last rate_limit_event)", U.describe(cu),
          "observed during Claude runs; `handoff doctor --probe` makes one tiny call to refresh it")
    holder = store.ProcessLock(paths.orchestrator_lock).holder()
    check(True, "orchestrator lock", f"held by {holder}" if holder else "free")
    for name, info in locks.list_all(paths).items():
        check(None, f"resource lock {name}", json.dumps(info)[:200], "release with `handoff lock release NAME` if stale")
    print("doctor: " + ("all required checks passed" if good else "required checks failed (see FAIL lines)"))
    return 0 if good else 1


def _current_task(q):
    for st in ("active", "checkpointed"):
        for t in q.tasks:
            if t["status"] == st:
                return t
    return q.next()


def cmd_status(args, cfg, paths):
    state = store.read_json_recover(paths.state, {}, None) or {}
    q = TaskQueue(paths.tasks)
    holder = store.ProcessLock(paths.orchestrator_lock).holder()
    usage = state.get("usage") or {}
    if args.refresh:
        usage["codex"] = providers.get(cfg, "codex").read_usage(providers.child_env(cfg, "codex", None))
    over = U.load_override(paths.usage_override, "codex") or U.load_override(paths.usage_override, "claude")
    print(f"repo:             {paths.repo}")
    print(f"orchestrator:     {'RUNNING ' + holder if holder else 'not running'}")
    print(f"active provider:  {state.get('active') or cfg['primary'] + ' (default)'}"
          + (f"   override: {state['override']}" if state.get("override") else ""))
    if state.get("switched_due_to"):
        print(f"switched due to:  {', '.join(state['switched_due_to'])}")
    for name in (cfg["primary"], cfg["secondary"]):
        un = (state.get("unavailable") or {}).get(name)
        auth = (state.get("auth") or {}).get(name)
        extra = f"  UNAVAILABLE: {un['reason']} until {store.now_iso(un['until'])}" if un else ""
        extra += "  AUTH FAILED" if auth and not auth.get("ok") else ""
        print(f"usage {name:<10} {U.describe(usage.get(name))}{extra}")
    if over:
        print(f"note:             simulated usage override active ({paths.usage_override})")
    t = _current_task(q)
    print(f"current task:     {summary_line(t) if t else 'none runnable'}")
    if t and t.get("checkpoint"):
        print(f"  checkpoint:     {t['checkpoint'].get('provider')} @ {str(t['checkpoint'].get('head'))[:10]} "
              f"verified={t['checkpoint'].get('verified')} next: {t['checkpoint'].get('next_action', '')[:100]}")
    counts = {s: sum(1 for x in q.tasks if x["status"] == s) for s in STATUSES}
    print("queue:            " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
    if state.get("last_run"):
        lr = state["last_run"]
        print(f"last run:         {lr['provider']} {lr['task']} -> {lr['outcome']} ({lr['status']}) at {lr['at']}  log {lr['log_dir']}")
    for name, info in locks.list_all(paths).items():
        print(f"lock {name}:        {info.get('owner')} task {info.get('task')} note {info.get('note')!r}")
    if args.json:
        print(json.dumps({"state": state, "current_task": t}, indent=2, default=str))
    return 0


def cmd_usage(args, cfg, paths):
    state = store.read_json_recover(paths.state, {}, None) or {}
    for name in (cfg["primary"], cfg["secondary"]):
        over = U.load_override(paths.usage_override, name)
        if over:
            u = over
        elif name == "codex" or args.probe:
            u = providers.get(cfg, name).read_usage(providers.child_env(cfg, name, None))
            if not u.get("error"):
                state.setdefault("usage", {})[name] = u
        else:
            u = (state.get("usage") or {}).get(name)
        print(f"{name:<7} {U.describe(u)}")
        if args.json:
            print(json.dumps(u, indent=2))
    store.write_json(paths.state, state)
    return 0


def cmd_task(args, cfg, paths):
    q = TaskQueue(paths.tasks)
    if args.task_cmd == "add":
        if args.terminal:
            terminals.spec_for(cfg, args.terminal)
        t = q.add(args.objective, args.priority, args.depends or [], args.capability, args.files or [],
                  args.accept or [], args.test or [], args.notes or "", args.terminal)
        print(f"added {t['id']}")
    elif args.task_cmd == "list":
        for t in q.tasks:
            if args.all or t["status"] not in ("completed",):
                print(summary_line(t))
    elif args.task_cmd == "show":
        print(json.dumps(q.get(args.id), indent=2))
    elif args.task_cmd == "set":
        fields = {}
        for kv in args.fields:
            k, _, v = kv.partition("=")
            if k in ("priority", "attempts"):
                v = int(v)
            elif k in ("depends_on", "files", "acceptance", "tests", "do_not_repeat"):
                v = [x for x in v.split(",") if x]
            elif k == "needs_terminal":
                v = v or None
                if v:
                    terminals.spec_for(cfg, v)
            elif k not in ("status", "objective", "capability", "notes", "assigned_provider"):
                raise TaskError(f"cannot set {k}")
            fields[k] = v
        if fields.get("status") == "pending":
            fields.setdefault("attempts", 0)
        q.update(args.id, **fields)
        print(summary_line(q.get(args.id)))
    return 0


def cmd_use(args, cfg, paths):
    state = store.read_json_recover(paths.state, {}, None) or {}
    if args.provider == "auto":
        state["override"] = None
        print("automatic provider selection restored")
    else:
        if args.provider not in cfg["providers"]:
            print(f"unknown provider {args.provider}")
            return 2
        state["override"] = args.provider
        print(f"pinned to {args.provider} until `handoff use auto`")
    if args.clear_unavailable:
        state["unavailable"] = {}
        state["auth"] = {}
        print("cleared unavailable/auth markers")
    store.write_json(paths.state, state)
    store.append_jsonl(paths.events, {"ts": store.now_iso(), "event": "manual_override", "provider": args.provider})
    return 0


def cmd_lock(args, cfg, paths):
    owner = getattr(args, "owner", None) or os.environ.get("HANDOFF_PROVIDER") or "human"
    task = os.environ.get("HANDOFF_TASK") or None
    try:
        if args.lock_cmd == "acquire":
            info = locks.acquire(paths, args.name, owner, task, args.note or "", args.pid)
            print(f"acquired {args.name} as {owner}" + (f" (previous: {info['previous']})" if info.get("previous") else ""))
        elif args.lock_cmd == "release":
            info = locks.release(paths, args.name, owner, args.note or "", args.force)
            print(f"released {args.name}" if info else f"{args.name} was not locked")
        else:
            for name, info in locks.list_all(paths).items():
                print(f"{name}: {json.dumps(info)}")
    except locks.LockError as exc:
        print(f"lock error: {exc}", file=sys.stderr)
        return 1
    store.append_jsonl(paths.events, {"ts": store.now_iso(), "event": f"lock_{args.lock_cmd}", "name": getattr(args, "name", None),
                                      "owner": owner, "note": getattr(args, "note", None)})
    return 0


def cmd_record(args, cfg, paths):
    rec = record.load(paths, lambda *a, **k: None)
    print(json.dumps(rec, indent=2) if rec else "no handoff record yet")
    return 0


def cmd_metrics(args, cfg, paths):
    ev = store.read_jsonl(paths.events)
    runs = [e for e in ev if e.get("event") == "run_end"]
    starts = [e for e in ev if e.get("event") == "run_start"]
    switches = [e for e in ev if e.get("event") == "switch"]
    print(f"events: {len(ev)}  runs: {len(runs)}  switches: {len(switches)}")
    for s in switches[-10:]:
        print(f"  switch {s['ts']} {s.get('from_provider')} -> {s.get('to_provider')}: {s.get('reason')} ({s.get('overhead_s')}s)")
    by = {}
    for r in runs:
        b = by.setdefault(r["provider"], {"runs": 0, "ok": 0, "completed": 0, "secs": 0.0, "outcomes": {}})
        b["runs"] += 1
        b["ok"] += r.get("outcome") == "ok"
        b["completed"] += r.get("status") == "completed"
        b["secs"] += r.get("duration_s") or 0
        b["outcomes"][r.get("outcome")] = b["outcomes"].get(r.get("outcome"), 0) + 1
    for name, b in by.items():
        print(f"  {name}: runs {b['runs']}, ok {b['ok']}, tasks completed {b['completed']}, "
              f"{b['secs'] / 60:.1f} min, outcomes {b['outcomes']}")
    if starts:
        avg = sum(s.get("prompt_chars", 0) for s in starts) / len(starts)
        print(f"  handoff context: avg prompt {avg:.0f} chars; resumed sessions {sum(1 for s in starts if s.get('resume'))}/{len(starts)}")
    per_task = {}
    for r in runs:
        per_task.setdefault(r["task"], []).append(r)
    repeated = {t: len(rs) for t, rs in per_task.items() if len(rs) > 2}
    if repeated:
        print(f"  tasks needing >2 runs (possible repeated work or unbounded tasks): {repeated}")
    fails = [e for e in ev if e.get("event") in ("session_resume_failed", "corrupt_file", "corrupt_record",
                                                  "transient_retries_exhausted", "api_key_detected")]
    if fails:
        print(f"  recovery problems: {len(fails)} (" + ", ".join(sorted({f['event'] for f in fails})) + ")")
    used = [(r["provider"], r.get("usage_before"), r.get("usage_after")) for r in runs if r.get("usage_before") is not None]
    if used:
        print("  usage before->after (last 5): " + "; ".join(f"{p} {b}->{a}" for p, b, a in used[-5:]))
    return 0


def cmd_terminal(args, cfg, paths):
    if args.list or not args.name:
        for name, spec in (cfg.get("terminals") or {}).items():
            state = "ready" if terminals.is_ready(paths.repo, spec) else "not ready"
            print(f"{name}: {state}  command: {spec.get('command')}  ready: {spec.get('ready')}")
        return 0
    orch_log = lambda event, echo=False, **kw: store.append_jsonl(paths.events, {"ts": store.now_iso(), "event": event, **kw})
    try:
        ok, detail = terminals.ensure(cfg, paths, args.name, log=orch_log, out=print, force=args.force, wait=not args.no_wait)
    except terminals.TerminalError as exc:
        print(f"terminal error: {exc}", file=sys.stderr)
        return 1
    print(f"{args.name}: {detail}")
    return 0 if ok or args.no_wait else 1


def cmd_run(args, cfg, paths):
    orch = Orchestrator(cfg, paths, dry_run=args.dry_run, usage_file=args.usage_file)
    return orch.run(max_runs=args.max_runs, task_id=args.task, pinned=args.provider, once=args.once)


def build_parser():
    ap = argparse.ArgumentParser(prog="handoff", description="Codex / Claude Code automatic handoff orchestrator")
    ap.add_argument("-C", "--repo", default=".", help="target repository (default: current directory)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create .handoff/, CLAUDE.md import of AGENTS.md")
    d = sub.add_parser("doctor", help="check installation, auth, usage interfaces and state")
    d.add_argument("--probe", action="store_true", help="make one tiny Claude call to refresh its usage")
    s = sub.add_parser("status", help="active provider, current task, usage")
    s.add_argument("--refresh", action="store_true", help="query Codex usage now")
    s.add_argument("--json", action="store_true")
    u = sub.add_parser("usage", help="show usage for both providers")
    u.add_argument("--probe", action="store_true", help="refresh Claude usage with one tiny call")
    u.add_argument("--json", action="store_true")
    r = sub.add_parser("run", help="start the automated workflow")
    r.add_argument("--dry-run", action="store_true", help="decide and print the prompt; run nothing")
    r.add_argument("--once", action="store_true", help="a single provider run")
    r.add_argument("--max-runs", type=int)
    r.add_argument("--task", help="work only on this task id")
    r.add_argument("--provider", choices=list(providers.PROVIDERS), help="force a provider for this invocation")
    r.add_argument("--usage-file", help="simulated usage JSON (see docs)")
    t = sub.add_parser("task", help="manage the task queue")
    tsub = t.add_subparsers(dest="task_cmd", required=True)
    ta = tsub.add_parser("add")
    ta.add_argument("objective")
    ta.add_argument("-p", "--priority", type=int, default=3, help="1 = highest")
    ta.add_argument("-d", "--depends", nargs="*")
    ta.add_argument("-c", "--capability", choices=CAPABILITIES, default="development")
    ta.add_argument("-f", "--files", nargs="*")
    ta.add_argument("-a", "--accept", action="append", help="acceptance criterion (repeatable)")
    ta.add_argument("-t", "--test", action="append", help="required test command (repeatable)")
    ta.add_argument("-n", "--notes")
    ta.add_argument("--terminal", help="operator terminal (from config) to open and wait for before running")
    tl = tsub.add_parser("list")
    tl.add_argument("--all", action="store_true")
    tsub.add_parser("show").add_argument("id")
    tset = tsub.add_parser("set", help="e.g. `handoff task set T3 status=pending priority=1`")
    tset.add_argument("id")
    tset.add_argument("fields", nargs="+")
    us = sub.add_parser("use", help="manual provider override: codex | claude | auto")
    us.add_argument("provider")
    us.add_argument("--clear-unavailable", action="store_true", help="forget exhausted/auth markers")
    lk = sub.add_parser("lock", help="exclusive resource locks (e.g. game testing)")
    lsub = lk.add_subparsers(dest="lock_cmd", required=True)
    la = lsub.add_parser("acquire")
    la.add_argument("name")
    la.add_argument("--note")
    la.add_argument("--pid", type=int, help="pid of a detached experiment that owns the resource")
    la.add_argument("--owner")
    lr = lsub.add_parser("release")
    lr.add_argument("name")
    lr.add_argument("--note")
    lr.add_argument("--force", action="store_true")
    lr.add_argument("--owner")
    lsub.add_parser("status")
    tm = sub.add_parser("terminal", help="open a configured operator terminal (operators only)")
    tm.add_argument("name", nargs="?")
    tm.add_argument("--list", action="store_true")
    tm.add_argument("--force", action="store_true", help="open even if an earlier launch is still pending")
    tm.add_argument("--no-wait", action="store_true", help="do not wait for the readiness check")
    sub.add_parser("record", help="print the latest handoff record")
    sub.add_parser("metrics", help="workflow efficiency summary")
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    repo = os.environ.get("HANDOFF_REPO") if args.repo == "." and os.environ.get("HANDOFF_REPO") else find_repo(args.repo)
    cfg, paths, problems = C.load(repo)
    if problems and args.cmd not in ("doctor", "init"):
        print("config problems: " + "; ".join(problems), file=sys.stderr)
        return 2
    try:
        if args.cmd == "init":
            return cmd_init(args, cfg, paths)
        if args.cmd == "doctor":
            return cmd_doctor(args, cfg, paths, problems)
        return {"status": cmd_status, "usage": cmd_usage, "task": cmd_task, "use": cmd_use, "lock": cmd_lock,
                "record": cmd_record, "metrics": cmd_metrics, "run": cmd_run, "terminal": cmd_terminal}[args.cmd](args, cfg, paths)
    except TaskError as exc:
        print(f"task error: {exc}", file=sys.stderr)
        return 1
