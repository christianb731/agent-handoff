"""Deterministic orchestration loop: pick task -> pick provider -> run -> record -> repeat."""
import os
import subprocess
import time

from . import gitstate, locks, providers, record, store, terminals, usage as U
from .tasks import TaskQueue

BIN_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin")

EXIT_OK, EXIT_CONFIG, EXIT_EXHAUSTED, EXIT_HOOK, EXIT_INTERRUPTED = 0, 2, 3, 4, 130

DEFAULT_STATE = {"active": None, "override": None, "switched_due_to": [], "usage": {},
                 "unavailable": {}, "auth": {}, "last_run": None, "switch_count": 0}


class Orchestrator:
    def __init__(self, cfg, paths, *, dry_run=False, usage_file=None, out=print,
                 clock=time.time, sleeper=time.sleep, provider_factory=providers.get):
        self.cfg, self.paths = cfg, paths
        self.dry_run = dry_run
        self.usage_file = usage_file or paths.usage_override
        self.out, self.clock, self.sleep = out, clock, sleeper
        self.factory = provider_factory
        os.makedirs(paths.run, exist_ok=True)
        self.state = store.read_json_recover(paths.state, {}, self.log) or {}
        for k, v in DEFAULT_STATE.items():
            self.state.setdefault(k, v if not isinstance(v, (dict, list)) else type(v)())
        self.queue = TaskQueue(paths.tasks, self.log)
        self.lock = store.ProcessLock(paths.orchestrator_lock)
        self._transient = {}

    # ---------- infrastructure ----------
    def log(self, event, echo=False, **kw):
        entry = {"ts": store.now_iso(), "t": round(self.clock(), 1), "event": event, **kw}
        store.append_jsonl(self.paths.events, entry)
        if echo:
            detail = " ".join(f"{k}={v}" for k, v in kw.items() if v not in (None, "", [], {}))
            self.out(f"[handoff] {event} {detail}"[:600])

    def save_state(self):
        store.write_json(self.paths.state, self.state)

    def env_for(self, provider, task_id=None):
        env = providers.child_env(self.cfg, provider, task_id)
        env["PATH"] = BIN_DIR + os.pathsep + env.get("PATH", "")
        env["HANDOFF_REPO"] = self.paths.repo
        return env

    def run_hooks(self, kind, cmds, env=None):
        results = []
        for cmd in cmds or []:
            try:
                p = subprocess.run(cmd, shell=True, cwd=self.paths.repo, capture_output=True, text=True,
                                   timeout=300, env=env)
                res = {"cmd": cmd, "exit": p.returncode, "output": (p.stdout + p.stderr)[-2000:]}
            except subprocess.TimeoutExpired:
                res = {"cmd": cmd, "exit": None, "output": "timed out after 300s"}
            results.append(res)
            self.log(f"hook_{kind}", echo=res["exit"] != 0, cmd=cmd, exit=res["exit"],
                     output=res["output"][-300:] if res["exit"] != 0 else "")
        return results

    # ---------- usage & availability ----------
    def usage(self, name, need_fresh=False):
        over = U.load_override(self.usage_file, name)
        if over is not None:
            return over  # simulated values are never cached, so real readings resume once removed
        cached = self.state["usage"].get(name)
        if name == "codex":
            u = self.factory(self.cfg, name).read_usage(self.env_for(name))
        else:
            max_age = self.cfg["claude_usage_max_age_minutes"] * 60
            fresh = cached and cached.get("windows") and self.clock() - cached.get("observed_at", 0) < max_age
            if fresh or not need_fresh or not self.cfg["claude_probe"] or self.dry_run:
                return cached or U.make(name, [], None, "no observation yet")
            self.log("usage_probe", provider=name, reason="cached usage stale or missing")
            u = self.factory(self.cfg, name).read_usage(self.env_for(name))
        if u.get("error"):
            self.log("usage_error", echo=True, provider=name, error=u["error"])
            if cached and cached.get("windows"):
                cached = dict(cached, error=u["error"])
                return cached
        self.state["usage"][name] = u
        return u

    def availability(self, name, u):
        auth = self.state["auth"].get(name)
        if auth and not auth.get("ok"):
            return False, f"auth: {auth.get('detail')}"
        un = self.state["unavailable"].get(name)
        if un:
            if un.get("until") and un["until"] > self.clock():
                return False, f"{un.get('reason')} until {store.now_iso(un['until'])}"
            self.state["unavailable"].pop(name, None)
        if (u or {}).get("allowed") is False:
            return False, "provider reports usage not allowed"
        mu = U.max_used(u)
        if mu is not None and mu >= self.cfg["thresholds"]["switch"]:
            return False, f"usage {mu:.0f}% >= switch threshold {self.cfg['thresholds']['switch']}%"
        return True, "ok"

    def _reset_time(self, name, u):
        un = self.state["unavailable"].get(name) or {}
        cands = [un.get("until")]
        hot = U.windows_at_or_above(u, self.cfg["thresholds"]["switch"])
        cands.append(U.earliest_reset(u, hot) if hot else None)
        if (u or {}).get("allowed") is False and not hot:
            cands.append(U.earliest_reset(u))
        cands = [c for c in cands if c]
        return max(cands) if cands else None

    def select(self, pinned=None):
        """Deterministic provider choice. Returns a decision dict."""
        prim, sec = self.cfg["primary"], self.cfg["secondary"]
        th = self.cfg["thresholds"]
        active = self.state.get("active") or prim
        pinned = pinned or self.state.get("override")
        d = {"provider": None, "switch_from": None, "reason": "", "prepare": False, "usage": {}, "wait_until": None}

        def look(name, fresh=False):
            u = self.usage(name, need_fresh=fresh)
            d["usage"][name] = u
            return u, *self.availability(name, u)

        if pinned:
            u, ok, why = look(pinned, fresh=True)
            if ok:
                d.update(provider=pinned, reason=f"manual override to {pinned}")
            else:
                d.update(reason=f"override provider {pinned} unavailable: {why}", wait_until=self._reset_time(pinned, u))
        elif active == prim:
            u, ok, why = look(prim)
            if ok:
                d.update(provider=prim, reason="primary available")
            else:
                u2, ok2, why2 = look(sec, fresh=True)
                if ok2:
                    d.update(provider=sec, reason=f"{prim} {why}")
                    d["switched_due_to"] = U.windows_at_or_above(u, th["switch"]) or ["limit"]
                else:
                    d.update(reason=f"{prim}: {why}; {sec}: {why2}",
                             wait_until=min(filter(None, [self._reset_time(prim, u), self._reset_time(sec, u2)]), default=None))
        else:
            u, ok, why = look(prim)
            due = self.state.get("switched_due_to") or []
            recovered = ok and all(
                (w["used_pct"] < th["return_below"]) for w in u.get("windows", []) if (not due or due == ["limit"] or w["name"] in due))
            if recovered:
                d.update(provider=prim, reason=f"{prim} recovered below {th['return_below']}% on {', '.join(due) or 'all windows'}")
            else:
                u2, ok2, why2 = look(sec, fresh=False)
                if ok2:
                    d.update(provider=sec, reason=f"staying on {sec}; {prim} not yet recovered ({why if not ok else 'above return threshold'})")
                elif ok:
                    d.update(provider=prim, reason=f"{sec} {why2}; {prim} usable though above return threshold")
                else:
                    d.update(reason=f"{prim}: {why}; {sec}: {why2}",
                             wait_until=min(filter(None, [self._reset_time(prim, u), self._reset_time(sec, u2)]), default=None))
        if d["provider"]:
            if d["provider"] != active:
                d["switch_from"] = active
            mu = U.max_used(d["usage"].get(d["provider"]))
            if mu is not None and mu >= th["prepare"]:
                d["prepare"] = True
        return d

    def usage_note(self, d):
        if not d["prepare"]:
            return ""
        u = d["usage"][d["provider"]]
        return (f"Your usage allowance is high ({U.describe(u)}). Finish and verify the current step, then end this run "
                f"with status 'checkpointed' at the next safe boundary and a precise next_action. Another assistant "
                f"will continue from your report.")

    # ---------- main loop ----------
    def check_auth(self, names):
        for name in names:
            ok, detail = self.factory(self.cfg, name).auth_check(self.env_for(name))
            self.state["auth"][name] = {"ok": ok, "detail": detail, "checked_at": self.clock()}
            self.log("auth_check", echo=not ok, provider=name, ok=ok, detail=detail)
        self.save_state()

    def run(self, max_runs=None, task_id=None, pinned=None, once=False):
        max_runs = 1 if once else (max_runs or self.cfg["max_runs"])
        got, holder = self.lock.acquire({"pid": os.getpid(), "started": store.now_iso()})
        if not got:
            self.out(f"[handoff] another orchestrator already owns this repository: {holder}")
            return EXIT_CONFIG
        try:
            self.check_auth([self.cfg["primary"], self.cfg["secondary"]])
            runs = 0
            while runs < max_runs:
                task = self.queue.next(task_id)
                if not task:
                    self.log("queue_empty", echo=True)
                    return EXIT_OK
                if task.get("needs_terminal") and not self.dry_run:
                    try:
                        ok, detail = terminals.ensure(self.cfg, self.paths, task["needs_terminal"], log=self.log,
                                                      out=self.out, sleep=self.sleep, clock=self.clock)
                    except terminals.TerminalError as exc:
                        ok, detail = False, str(exc)
                    if not ok:
                        self.log("terminal_blocked", echo=True, task=task["id"], terminal=task["needs_terminal"], detail=detail)
                        self.out(f"[handoff] {task['id']} needs terminal '{task['needs_terminal']}': {detail}. No provider was run.")
                        return EXIT_HOOK
                d = self.select(pinned)
                self.save_state()
                self.log("decision", echo=True, task=task["id"], provider=d["provider"], switch_from=d["switch_from"],
                         reason=d["reason"], prepare=d["prepare"],
                         usage={k: U.describe(v) for k, v in d["usage"].items()})
                if not d["provider"]:
                    code = self.handle_exhausted(d)
                    if code is None:
                        continue
                    return code
                if self.dry_run:
                    self.dry_run_report(task, d)
                    return EXIT_OK
                if d["switch_from"]:
                    self.transfer(d["switch_from"], d["provider"], d["reason"], d.get("switched_due_to"))
                elif not self.state.get("active"):
                    self.state["active"] = d["provider"]
                pre = self.run_hooks("pre_run", self.cfg["hooks"].get("pre_run"), self.env_for(d["provider"], task["id"]))
                if any(h["exit"] != 0 for h in pre):
                    self.out("[handoff] a pre_run hook failed; stopping before any provider runs. See events.jsonl.")
                    return EXIT_HOOK
                res = self.execute(task, d)
                runs += 1
                if res.get("detail") == "operator interrupt":
                    return EXIT_INTERRUPTED
                if task_id and self.queue.get(task_id)["status"] in ("completed", "blocked", "failed"):
                    return EXIT_OK
            self.log("max_runs_reached", echo=True, runs=runs)
            return EXIT_OK
        finally:
            self.save_state()
            self.lock.release()

    def handle_exhausted(self, d):
        until = d.get("wait_until")
        self.log("all_unavailable", echo=True, reason=d["reason"], wait_until=store.now_iso(until) if until else None)
        if self.dry_run or self.cfg["on_all_exhausted"] == "stop":
            self.out("[handoff] no provider available; project state is preserved. Stopping.")
            return EXIT_EXHAUSTED
        now = self.clock()
        target = (until + 60) if until else now + self.cfg["unknown_reset_recheck_minutes"] * 60
        if target - now > self.cfg["max_wait_hours"] * 3600:
            self.out(f"[handoff] next reset {store.now_iso(target)} is beyond max_wait_hours; stopping.")
            return EXIT_EXHAUSTED
        self.out(f"[handoff] waiting until {store.now_iso(target)} for a provider reset (Ctrl+C to stop).")
        try:
            while self.clock() < target:
                self.sleep(min(300, max(1, target - self.clock())))
        except KeyboardInterrupt:
            return EXIT_INTERRUPTED
        # Force fresh observations after the wait.
        for name in list(self.state["unavailable"]):
            if self.state["unavailable"][name].get("until", 0) <= self.clock():
                self.state["unavailable"].pop(name)
        return None

    def dry_run_report(self, task, d):
        prov = d["provider"]
        session = (task.get("sessions") or {}).get(prov) or {}
        prompt, _, _ = self.compose(task, prov, d, session.get("id"))
        p = self.factory(self.cfg, prov)
        store.write_json(self.paths.schema, record.FINAL_SCHEMA)
        self.out(f"[dry-run] would run {prov} on {task['id']} (resume={session.get('id')}) "
                 f"model={p.model_for(task['capability'])}")
        if task.get("needs_terminal"):
            name = task["needs_terminal"]
            try:
                spec = terminals.spec_for(self.cfg, name)
                state = "ready" if terminals.is_ready(self.paths.repo, spec) else "not ready: would open it and wait"
                self.out(f"[dry-run] terminal '{name}' ({spec['command']}): {state}")
            except terminals.TerminalError as exc:
                self.out(f"[dry-run] terminal '{name}': {exc}")
        if d["switch_from"]:
            self.out(f"[dry-run] would transfer ownership {d['switch_from']} -> {prov}: {d['reason']}")
        self.out(f"[dry-run] command: {' '.join(p.build_cmd(p.model_for(task['capability']), self.paths.schema, session.get('id'), self.paths.repo)[:6])} ...")
        self.out(f"[dry-run] prompt ({len(prompt)} chars):\n{prompt}")

    # ---------- one run ----------
    def compose(self, task, prov, d, session_id):
        rec = record.load(self.paths, self.log)
        git = gitstate.snapshot(self.paths.repo)
        session = (task.get("sessions") or {}).get(prov) or {}
        base = session.get("last_head") if session_id else ((rec or {}).get("git") or {}).get("head")
        since = gitstate.log_since(self.paths.repo, base) if base and base != git.get("head") else []
        resources = {name: None for name in self.cfg.get("resources", {})}
        resources.update(locks.list_all(self.paths))
        operator_note = ""
        if task.get("needs_terminal"):
            spec = (self.cfg.get("terminals") or {}).get(task["needs_terminal"]) or {}
            operator_note = (f"The operator's terminal '{task['needs_terminal']}' (`{spec.get('command')}`) is open and "
                             f"passed its readiness check (`{spec.get('ready')}`). It belongs to the operator: do not start, "
                             f"close or answer prompts for it.")
        prompt = record.build_prompt(task, rec, git, since, resources, self.cfg,
                                     provider=prov, resuming=bool(session_id), usage_note=self.usage_note(d),
                                     operator_note=operator_note)
        return prompt, rec, git

    def execute(self, task, d):
        prov_name = d["provider"]
        prov = self.factory(self.cfg, prov_name)
        store.write_json(self.paths.schema, record.FINAL_SCHEMA)
        session = (task.get("sessions") or {}).get(prov_name) or {}
        session_id = session.get("id")
        prompt, _, git_before = self.compose(task, prov_name, d, session_id)
        self.queue.update(task["id"], status="active", assigned_provider=prov_name)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        log_dir = os.path.join(self.paths.logs, f"{stamp}-{prov_name}-{task['id']}")
        usage_before = d["usage"].get(prov_name)
        self.log("run_start", echo=True, task=task["id"], provider=prov_name, resume=session_id,
                 capability=task["capability"], prompt_chars=len(prompt), log_dir=os.path.relpath(log_dir, self.paths.repo),
                 usage_before=U.max_used(usage_before))
        res = self._invoke(prov, task, prompt, log_dir, session_id)
        if res["outcome"] == "session_missing" and session_id:
            self.log("session_resume_failed", echo=True, provider=prov_name, session=session_id, matched=res["matched"])
            sessions = dict(self.queue.get(task["id"]).get("sessions") or {})
            sessions.pop(prov_name, None)
            task = self.queue.update(task["id"], sessions=sessions)
            prompt, _, _ = self.compose(task, prov_name, d, None)
            res = self._invoke(prov, task, prompt, log_dir + "-fresh", None)
            log_dir = log_dir + "-fresh"
        return self.after_run(task, prov_name, res, git_before, usage_before, log_dir)

    def _invoke(self, prov, task, prompt, log_dir, session_id):
        th = self.cfg["thresholds"]
        last = {"t": self.clock()}

        def should_interrupt(st):
            over = U.load_override(self.usage_file, prov.name)
            u = over or st.get("usage")
            if prov.name == "codex" and not over and self.clock() - last["t"] >= self.cfg["poll_seconds"]:
                last["t"] = self.clock()
                u = prov.read_usage(self.env_for(prov.name))
                if not u.get("error"):
                    self.state["usage"]["codex"] = u
            mu = U.max_used(u)
            if mu is not None and mu >= th["interrupt"]:
                return f"usage {mu:.0f}% >= interrupt threshold {th['interrupt']}%"
            return None

        try:
            return prov.run(prompt, repo=self.paths.repo, capability=task["capability"], schema_path=self.paths.schema,
                            log_dir=log_dir, env=self.env_for(prov.name, task["id"]), session_id=session_id,
                            timeout_s=self.cfg["run_timeout_minutes"] * 60, should_interrupt=should_interrupt,
                            poll_s=min(5, self.cfg["poll_seconds"]))
        except KeyboardInterrupt:
            # Provider.run handles SIGINT forwarding; reaching here means the wait itself was interrupted.
            return providers.RunResult(provider=prov.name, outcome="interrupted", detail="operator interrupt",
                                       session_id=session_id, log_dir=log_dir, structured=None)

    def after_run(self, task, prov_name, res, git_before, usage_before, log_dir):
        cfg, tid = self.cfg, task["id"]
        outcome = res["outcome"]
        # Safety: a subscription login must have served the run.
        if prov_name == "claude" and res.get("api_key_source") not in (None, "none"):
            self.state["unavailable"][prov_name] = {"reason": f"API key source {res['api_key_source']} detected",
                                                    "until": self.clock() + 10 * 365 * 86400}
            self.log("api_key_detected", echo=True, provider=prov_name, source=res["api_key_source"],
                     hint="unset the API key variable or helper; handoff refuses paid API usage")
        # Usage after the run.
        if res.get("usage"):
            self.state["usage"][prov_name] = res["usage"]
        elif prov_name == "codex" and not self.dry_run:
            self.usage(prov_name)
        usage_after = U.load_override(self.usage_file, prov_name) or self.state["usage"].get(prov_name)
        if outcome == "usage_limit":
            u = usage_after or {}
            until = U.earliest_reset(u, U.windows_at_or_above(u, cfg["thresholds"]["switch"]) or None) \
                or self.clock() + cfg["unknown_reset_recheck_minutes"] * 60
            self.state["unavailable"][prov_name] = {"reason": "usage limit reached", "until": until}
        if outcome == "auth":
            self.state["auth"][prov_name] = {"ok": False, "detail": res.get("matched"), "checked_at": self.clock()}

        git_after = gitstate.snapshot(self.paths.repo)
        resources = self.park_resources(prov_name)
        push = None
        if cfg["git"].get("auto_push") and outcome == "ok" and git_after.get("ahead"):
            ok, detail = gitstate.push(self.paths.repo, cfg["git"].get("remote", "origin"))
            push = {"ok": ok, "detail": detail}
            self.log("git_push", echo=True, ok=ok, detail=detail)
            git_after = gitstate.snapshot(self.paths.repo)

        structured = res.get("structured")
        problems = record.validate_structured(structured) if structured is not None else ["no final JSON"]
        valid = outcome == "ok" and not problems
        if outcome == "ok" and problems:
            outcome = res["outcome"] = "no_result"
            res["structured"] = None
        status_override = None if valid else "interrupted" if outcome in ("usage_limit", "interrupted", "timeout") else "checkpointed"
        rec = record.build(task, prov_name, res, git_after, resources, "provider" if valid else "reconstructed",
                           os.path.relpath(log_dir, self.paths.repo), status_override)
        if git_before.get("head") and git_before.get("head") != git_after.get("head"):
            rec["run"]["commits"] = gitstate.log_since(self.paths.repo, git_before["head"])
        if push:
            rec["push"] = push
        record.save(self.paths, rec)

        # Task bookkeeping.
        task = self.queue.get(tid)
        if res.get("session_id"):
            task.setdefault("sessions", {})[prov_name] = {"id": res["session_id"], "last_head": git_after.get("head"),
                                                          "at": store.now_iso()}
        checkpoint = {"at": store.now_iso(), "provider": prov_name, "head": git_after.get("head"),
                      "dirty_count": git_after.get("dirty_count"), "summary": rec["summary"][:500],
                      "next_action": rec["next_action"][:500], "verified": valid,
                      "interrupted": outcome in ("usage_limit", "interrupted", "timeout", "crash", "no_result")}
        if valid:
            new_status = {"completed": "completed", "checkpointed": "checkpointed",
                          "blocked": "blocked", "failed": "failed"}[structured["status"]]
            self.queue.update(tid, status=new_status, checkpoint=None if new_status == "completed" else checkpoint,
                              sessions=task.get("sessions", {}))
            self._transient.pop(tid, None)
        else:
            self.queue.update(tid, status="checkpointed", checkpoint=checkpoint, sessions=task.get("sessions", {}))
            kind = outcome
            if outcome == "transient":
                n = self._transient[tid] = self._transient.get(tid, 0) + 1
                if n > cfg["max_transient_retries"]:
                    kind = "crash"
                    self.log("transient_retries_exhausted", echo=True, task=tid, provider=prov_name)
                else:
                    self.sleep(min(300, 30 * 2 ** (n - 1)))
            if outcome == "interrupted" and res.get("detail") == "operator interrupt":
                kind = "interrupted"
            self.queue.record_failure(tid, prov_name, kind, f"{res.get('matched')} {res.get('detail') or ''} "
                                      f"{(res.get('errors') or [''])[-1]}", cfg["max_task_attempts"])
        self.queue.add_do_not_repeat(tid, rec.get("failed_approaches"))

        tests = rec.get("tests") or []
        self.state["last_run"] = {"task": tid, "provider": prov_name, "outcome": outcome,
                                  "status": self.queue.get(tid)["status"], "at": store.now_iso(),
                                  "log_dir": os.path.relpath(log_dir, self.paths.repo)}
        self.save_state()
        self.log("run_end", echo=True, task=tid, provider=prov_name, outcome=outcome, matched=res.get("matched"),
                 status=self.queue.get(tid)["status"], duration_s=res.get("duration_s"), exit=res.get("exit_code"),
                 session=res.get("session_id"), usage_before=U.max_used(usage_before), usage_after=U.max_used(usage_after),
                 tokens=res.get("tokens"), head_before=git_before.get("head"), head_after=git_after.get("head"),
                 tests_passed=sum(t.get("result") == "passed" for t in tests),
                 tests_failed=sum(t.get("result") == "failed" for t in tests),
                 hint=None if outcome == "ok" else res.get("hint"), problems=problems if outcome != "ok" else None)
        return res

    def park_resources(self, owner):
        """Park every lock still held by a provider whose process has exited."""
        out = {}
        for name, info in locks.list_all(self.paths).items():
            info = info or {}
            if info.get("owner") == owner:
                hooks = (self.cfg["resources"].get(name) or {}).get("on_park", [])
                hook_out = self.run_hooks("on_park", hooks, self.env_for(owner)) if hooks else []
                parked, info = locks.park(self.paths, name, owner,
                                          state=[{"cmd": h["cmd"], "exit": h["exit"], "output": h["output"][-2000:]} for h in hook_out] or None)
                self.log("resource_parked" if parked else "resource_still_running", echo=True,
                         resource=name, owner=owner, pid=info.get("pid"))
            out[name] = info
        return out

    def transfer(self, from_p, to_p, reason, switched_due_to=None):
        t0 = self.clock()
        hooks = self.run_hooks("pre_handoff", self.cfg["hooks"].get("pre_handoff"), self.env_for(from_p))
        resources = self.park_resources(from_p)
        git = gitstate.snapshot(self.paths.repo)
        rec = record.load(self.paths, self.log)
        if rec is not None:
            rec["handoff"] = {"from": from_p, "to": to_p, "reason": reason, "at": store.now_iso(),
                              "git_now": {k: git.get(k) for k in ("head", "dirty_count", "ahead")},
                              "hooks": hooks, "resources": resources}
            record.save(self.paths, rec)
        self.state["active"] = to_p
        self.state["switch_count"] = self.state.get("switch_count", 0) + 1
        self.state["switched_due_to"] = (switched_due_to or []) if to_p == self.cfg["secondary"] else []
        self.save_state()
        self.log("switch", echo=True, from_provider=from_p, to_provider=to_p, reason=reason,
                 overhead_s=round(self.clock() - t0, 2), head=git.get("head"), dirty=git.get("dirty_count"))
