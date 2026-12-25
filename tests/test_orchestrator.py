"""End-to-end scenarios against fake provider CLIs. Run: python3 -m unittest -v"""
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout

from handoff import config as C, locks, providers, record, store, usage as U
from handoff.orchestrator import Orchestrator, EXIT_EXHAUSTED, EXIT_OK
from handoff.tasks import TaskQueue

HERE = os.path.dirname(os.path.abspath(__file__))
FAKES = os.path.join(HERE, "fakes")
BIN = os.path.join(os.path.dirname(HERE), "bin")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()


def codex_payload(primary, secondary=10, allowed=True, reset_in=3600):
    now = int(time.time())
    snap = {"limitId": "codex", "primary": {"usedPercent": primary, "windowDurationMins": 300, "resetsAt": now + reset_in},
            "secondary": {"usedPercent": secondary, "windowDurationMins": 10080, "resetsAt": now + 7 * 86400},
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}, "planType": "plus",
            "rateLimitReachedType": None}
    return {"ordinaryUsageAllowed": allowed, "rateLimits": snap, "rateLimitsByLimitId": {"codex": snap}}


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="handoff-test-")
        self.repo = os.path.join(self.tmp, "repo")
        self.fake = os.path.join(self.tmp, "fake")
        os.makedirs(self.repo)
        os.makedirs(self.fake)
        self.remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "test")
        with open(os.path.join(self.repo, "AGENTS.md"), "w") as fh:
            fh.write("# test\n")
        os.makedirs(os.path.join(self.repo, ".handoff"))
        with open(os.path.join(self.repo, ".handoff", ".gitignore"), "w") as fh:
            fh.write("run/\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "remote", "add", "origin", self.remote)
        git(self.repo, "push", "-qu", "origin", "main")
        self.cfg_over = {"providers": {"codex": {"binary": os.path.join(FAKES, "codex")},
                                       "claude": {"binary": os.path.join(FAKES, "claude")}},
                         "claude_probe": False}
        self.env_backup = dict(os.environ)
        os.environ["FAKE_DIR"] = self.fake
        os.environ["PATH"] = BIN + os.pathsep + os.environ["PATH"]
        os.environ["ANTHROPIC_API_KEY"] = "sk-should-be-scrubbed"
        self.set_codex(50)
        self.scenario({})
        self.out = []
        self.clock_now = time.time()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        bgpid = os.path.join(self.fake, "bg.pid")
        if os.path.exists(bgpid):
            try:
                with open(bgpid) as fh:
                    os.kill(int(fh.read()), 9)
            except ProcessLookupError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def set_codex(self, primary, secondary=10, allowed=True):
        store.write_json(os.path.join(self.fake, "codex_usage.json"), codex_payload(primary, secondary, allowed))

    def scenario(self, scen):
        store.write_json(os.path.join(self.fake, "scenario.json"), scen)

    def orch(self, extra=None, **kw):
        store.write_json(os.path.join(self.repo, ".handoff", "config.json"), C.deep_merge(self.cfg_over, extra or {}))
        cfg, paths, problems = C.load(self.repo)
        self.assertEqual(problems, [])
        self.paths = paths
        return Orchestrator(cfg, paths, out=self.out.append, sleeper=lambda s: None,
                            usage_file=os.path.join(self.fake, "usage_override.json"), **kw)

    def add_task(self, objective="Implement feature", **kw):
        cfg, paths, _ = C.load(self.repo)
        return TaskQueue(paths.tasks).add(objective, **kw)

    def calls(self):
        path = os.path.join(self.fake, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return [json.loads(line) for line in fh]

    def events(self, name=None):
        ev = store.read_jsonl(os.path.join(self.repo, ".handoff", "run", "events.jsonl"))
        return [e for e in ev if name is None or e["event"] == name]

    def task(self, tid):
        return TaskQueue(os.path.join(self.repo, ".handoff", "tasks.json")).get(tid)


class TestScenarios(Harness):
    def test_normal_codex_execution(self):
        t = self.add_task()
        code = self.orch().run(max_runs=3)
        self.assertEqual(code, EXIT_OK)
        calls = self.calls()
        self.assertEqual([c["kind"] for c in calls], ["codex"])
        self.assertEqual(self.task(t["id"])["status"], "completed")
        self.assertFalse(calls[0]["env_api_key"], "API key env must be scrubbed")
        self.assertEqual(calls[0]["env_provider"], "codex")
        argv = calls[0]["argv"]
        self.assertEqual(argv[argv.index("--output-schema") + 1], self.paths.schema)
        self.assertIn(f'sandbox_workspace_write.writable_roots=["{self.repo}/.git"]', argv)
        rec = record.load(self.paths, lambda *a, **k: None)
        self.assertEqual(rec["source"], "provider")
        self.assertEqual(self.events("switch"), [])

    def test_codex_invalid_schema_checkpoints(self):
        task = self.add_task()
        self.scenario({"codex": [{"kind": "ok", "overrides": {
            "tests": [{"command": "test", "result": "unknown", "details": ""}]}}]})
        self.orch().run(once=True)
        self.assertEqual(self.events("run_end")[0]["outcome"], "no_result")
        self.assertEqual(self.task(task["id"])["status"], "checkpointed")
        self.assertEqual(record.load(self.paths, lambda *a, **k: None)["source"], "reconstructed")

    def test_codex_included_usage_exhausted(self):
        self.add_task()
        self.scenario({"codex": [{"kind": "usage_limit", "message": "Your included usage is exhausted."}]})
        self.orch().run(once=True)
        self.assertEqual(self.events("run_end")[0]["outcome"], "usage_limit")

    def test_prepare_threshold_adds_checkpoint_instruction(self):
        self.set_codex(86)
        self.add_task()
        self.orch().run(once=True)
        self.assertIn("Your usage allowance is high", self.calls()[0]["prompt"])

    def test_preemptive_handoff_to_claude_and_continuation(self):
        t = self.add_task()
        self.scenario({"codex": [{"kind": "ok", "status": "checkpointed", "write": {"a.py": "A\n"}, "commit": True,
                                  "failed_approaches": ["regex parser too slow"]}],
                       "claude": [{"kind": "ok", "status": "completed"}]})
        o = self.orch()
        o.run(once=True)
        self.assertEqual(self.task(t["id"])["status"], "checkpointed")
        self.set_codex(92)
        o = self.orch()
        o.run(once=True)
        calls = self.calls()
        self.assertEqual([c["kind"] for c in calls], ["codex", "claude"])
        p = calls[1]["prompt"]
        self.assertIn("did part A", p)             # completed work carried over
        self.assertIn("do part B", p)              # next action carried over
        self.assertIn("regex parser too slow", p)  # failed approach not repeated
        self.assertIn("fake codex work", p)        # commit made by codex shown
        sw = self.events("switch")
        self.assertEqual(len(sw), 1)
        self.assertEqual((sw[0]["from_provider"], sw[0]["to_provider"]), ("codex", "claude"))
        self.assertEqual(o.state["switched_due_to"], ["5h"])
        self.assertEqual(self.task(t["id"])["status"], "completed")
        self.assertEqual(self.task(t["id"])["sessions"].keys(), {"codex", "claude"})

    def test_unexpected_codex_exhaustion_mid_task(self):
        t = self.add_task()
        self.scenario({"codex": [{"kind": "usage_limit", "write": {"wip.py": "half done\n"}}],
                       "claude": [{"kind": "ok"}]})
        self.orch().run(max_runs=2)
        calls = self.calls()
        self.assertEqual([c["kind"] for c in calls], ["codex", "claude"])
        ev = self.events("run_end")
        self.assertEqual(ev[0]["outcome"], "usage_limit")
        self.assertTrue(os.path.exists(os.path.join(self.repo, "wip.py")), "working tree preserved")
        self.assertIn("wip.py", calls[1]["prompt"])
        self.assertIn("reconstructed", calls[1]["prompt"])
        self.assertIn("Unverified", calls[1]["prompt"])
        self.assertEqual(self.task(t["id"])["status"], "completed")
        self.assertEqual(self.task(t["id"])["attempts"], 0, "usage limits are not counted as task failures")

    def test_claude_exhaustion_returns_to_usable_codex(self):
        self.add_task()
        self.add_task("second")
        o = self.orch()
        o.state.update(active="claude", switched_due_to=["5h"])
        o.save_state()
        self.set_codex(60)  # usable but above return threshold
        self.scenario({"claude": [{"kind": "usage_limit"}], "codex": [{"kind": "ok"}]})
        self.orch().run(max_runs=2)
        kinds = [c["kind"] for c in self.calls()]
        self.assertEqual(kinds, ["claude", "codex"])
        st = store.read_json(self.paths.state)
        self.assertIn("claude", st["unavailable"])
        self.assertEqual(st["active"], "codex")

    def test_automatic_return_with_hysteresis(self):
        self.add_task()
        self.add_task("second")
        o = self.orch()
        o.state.update(active="claude", switched_due_to=["5h"])
        o.save_state()
        self.set_codex(50, secondary=45)  # 5h above return threshold: stay on claude
        self.orch().run(once=True)
        self.assertEqual(self.calls()[-1]["kind"], "claude")
        self.set_codex(10, secondary=45)  # 5h recovered; weekly 45% does not block return
        self.orch().run(once=True)
        self.assertEqual(self.calls()[-1]["kind"], "codex")
        self.assertEqual(self.events("switch")[-1]["to_provider"], "codex")

    def test_both_unavailable_stop(self):
        self.add_task()
        self.set_codex(95)
        o = self.orch({"on_all_exhausted": "stop"})
        o.state["unavailable"]["claude"] = {"reason": "usage limit reached", "until": time.time() + 3600}
        o.save_state()
        self.assertEqual(self.orch({"on_all_exhausted": "stop"}).run(), EXIT_EXHAUSTED)
        self.assertEqual(self.calls(), [])
        self.assertTrue(self.events("all_unavailable"))

    def test_both_unavailable_wait_for_reset(self):
        self.add_task()
        self.set_codex(95)
        o = self.orch()
        o.state["unavailable"]["claude"] = {"reason": "usage limit reached", "until": time.time() + 1800}
        o.save_state()
        o = self.orch()
        clock = {"t": time.time()}
        o.clock = lambda: clock["t"]

        def sleeper(s):
            clock["t"] += s
            self.set_codex(5)  # quota reset happened while waiting
        o.sleep = sleeper
        self.assertEqual(o.run(max_runs=1), EXIT_OK)
        self.assertEqual([c["kind"] for c in self.calls()], ["codex"])

    def test_interrupt_at_threshold_mid_run(self):
        t = self.add_task()
        self.scenario({"codex": [{"kind": "raise_usage", "write": {"partial.py": "x\n"}, "seconds": 60}],
                       "claude": [{"kind": "ok"}]})
        o = self.orch({"poll_seconds": 1})
        o.run(once=True)
        end = self.events("run_end")[-1]
        self.assertEqual(end["outcome"], "interrupted")
        self.assertLess(end["duration_s"], 45)
        self.assertEqual(self.task(t["id"])["status"], "checkpointed")
        self.assertTrue(self.task(t["id"])["checkpoint"]["interrupted"])
        self.assertEqual(record.load(self.paths, lambda *a, **k: None)["status"], "interrupted")

    def test_uncommitted_changes_reported_not_verified(self):
        t = self.add_task()
        self.scenario({"codex": [{"kind": "no_result", "write": {"src/x.py": "draft\n"}}]})
        self.orch().run(once=True)
        rec = record.load(self.paths, lambda *a, **k: None)
        self.assertEqual(rec["source"], "reconstructed")
        self.assertTrue(any("src/" in d for d in rec["git"]["dirty"]))
        self.assertFalse(self.task(t["id"])["checkpoint"]["verified"])
        self.assertEqual(self.task(t["id"])["attempts"], 1)

    def test_failed_git_push_retains_commit(self):
        self.add_task()
        git(self.repo, "remote", "set-url", "origin", os.path.join(self.tmp, "missing.git"))
        self.scenario({"codex": [{"kind": "ok", "write": {"b.py": "b\n"}, "commit": True}]})
        self.orch({"git": {"auto_push": True}}).run(once=True)
        rec = record.load(self.paths, lambda *a, **k: None)
        self.assertFalse(rec["push"]["ok"])
        self.assertIn("fake codex work", git(self.repo, "log", "--oneline", "-1"))

    def test_successful_auto_push_verified(self):
        self.add_task()
        self.scenario({"codex": [{"kind": "ok", "write": {"b.py": "b\n"}, "commit": True}]})
        self.orch({"git": {"auto_push": True}}).run(once=True)
        rec = record.load(self.paths, lambda *a, **k: None)
        self.assertTrue(rec["push"]["ok"], rec["push"])
        self.assertEqual(git(self.remote, "rev-parse", "main"), git(self.repo, "rev-parse", "HEAD"))

    def test_missing_codex_auth_uses_claude(self):
        self.add_task()
        open(os.path.join(self.fake, "codex.noauth"), "w").close()
        self.orch().run(once=True)
        self.assertEqual([c["kind"] for c in self.calls()], ["claude"])
        self.assertFalse(self.events("auth_check")[0]["ok"])

    def test_auth_error_during_run(self):
        self.add_task()
        self.scenario({"codex": [{"kind": "auth_error"}], "claude": [{"kind": "ok"}]})
        self.orch().run(max_runs=2)
        self.assertEqual(self.events("run_end")[0]["outcome"], "auth")
        self.assertEqual([c["kind"] for c in self.calls()], ["codex", "claude"])

    def test_provider_crash_until_failed(self):
        t = self.add_task()
        self.scenario({"codex": [{"kind": "crash"}]})
        self.orch({"max_task_attempts": 2}).run(max_runs=5)
        self.assertEqual(self.task(t["id"])["status"], "failed")
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.events("run_end")[0]["outcome"], "crash")
        self.assertIn("stderr", self.events("run_end")[0]["hint"])

    def test_transient_error_is_retried(self):
        t = self.add_task()
        self.scenario({"codex": [{"kind": "transient"}, {"kind": "ok"}]})
        self.orch().run(max_runs=3)
        self.assertEqual([e["outcome"] for e in self.events("run_end")], ["transient", "ok"])
        self.assertEqual(self.task(t["id"])["attempts"], 0)

    def test_stale_session_falls_back_to_fresh(self):
        t = self.add_task()
        q = TaskQueue(os.path.join(self.repo, ".handoff", "tasks.json"))
        q.update(t["id"], status="checkpointed", sessions={"codex": {"id": "gone-123", "last_head": None}})
        self.scenario({"codex": [{"kind": "session_missing"}, {"kind": "ok"}]})
        self.orch().run(once=True)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("gone-123", calls[0]["argv"])
        self.assertNotIn("resume", calls[1]["argv"])
        self.assertTrue(self.events("session_resume_failed"))
        self.assertEqual(self.task(t["id"])["status"], "completed")

    def test_resume_same_provider_session_with_reconciliation(self):
        self.cfg_over["providers"]["codex"]["args"] = ["--sandbox=workspace-write"]
        t = self.add_task()
        self.scenario({"codex": [{"kind": "ok", "status": "checkpointed"}, {"kind": "ok"}]})
        self.orch().run(once=True)
        sid = self.task(t["id"])["sessions"]["codex"]["id"]
        with open(os.path.join(self.repo, "human.txt"), "w") as fh:
            fh.write("x")
        git(self.repo, "add", "human.txt")
        git(self.repo, "commit", "-qm", "human edit between runs")
        self.orch().run(once=True)
        c = self.calls()[-1]
        self.assertEqual(c["argv"][1:3], ["resume", sid])
        self.assertIn("-c", c["argv"])  # sandbox translated for exec resume
        self.assertIn('sandbox_mode="workspace-write"', c["argv"])
        self.assertNotIn("--sandbox=workspace-write", c["argv"])
        self.assertNotIn("-s", c["argv"])
        self.assertIn("Reconcile", c["prompt"])
        self.assertIn("human edit between runs", c["prompt"])

    def test_game_lock_parked_after_run_and_visible_to_next(self):
        self.add_task()
        self.add_task("second")
        self.scenario({"codex": [{"kind": "ok", "lock": "game"}], "claude": [{"kind": "ok"}]})
        extra = {"resources": {"game": {"on_park": ["echo released-inputs paused=yes"]}}}
        self.orch(extra).run(once=True)
        info = locks.read(self.paths, "game")
        self.assertEqual(info["owner"], "parked")
        self.assertEqual(info["parked_from"], "codex")
        self.assertIn("paused=yes", info["state"][0]["output"])
        self.set_codex(95)
        self.orch(extra).run(once=True)
        p = self.calls()[-1]["prompt"]
        self.assertIn("game: owner parked", p)
        self.assertIn("paused=yes", p)

    def test_detached_experiment_lock_not_parked(self):
        self.add_task()
        self.scenario({"codex": [{"kind": "ok", "lock": "game", "lock_pid": True}]})
        self.orch().run(once=True)
        self.assertEqual(locks.read(self.paths, "game")["owner"], "codex")
        self.assertTrue(self.events("resource_still_running"))

    def test_conflicting_game_ownership(self):
        cfg, paths, _ = C.load(self.repo)
        locks.acquire(paths, "game", "codex", "T1")
        with self.assertRaises(locks.LockError):
            locks.acquire(paths, "game", "claude", "T1")
        with self.assertRaises(locks.LockError):
            locks.release(paths, "game", "claude")
        locks.park(paths, "game", "codex")
        info = locks.acquire(paths, "game", "claude", "T1", "taking over")
        self.assertEqual(info["owner"], "claude")
        self.assertEqual(info["previous"]["parked_from"], "codex")

    def test_corrupted_handoff_record_and_state(self):
        self.add_task()
        os.makedirs(os.path.join(self.repo, ".handoff", "run"), exist_ok=True)
        with open(os.path.join(self.repo, ".handoff", "handoff.json"), "w") as fh:
            fh.write('{"task_id": "T1", "summ')
        with open(os.path.join(self.repo, ".handoff", "run", "state.json"), "w") as fh:
            fh.write("not json")
        self.assertEqual(self.orch().run(once=True), EXIT_OK)
        names = os.listdir(os.path.join(self.repo, ".handoff"))
        self.assertTrue(any(n.startswith("handoff.json.corrupt-") for n in names))
        self.assertTrue(self.events("corrupt_file"))
        self.assertEqual(record.load(self.paths, lambda *a, **k: None)["source"], "provider")

    def test_incomplete_structured_result_is_not_trusted(self):
        t = self.add_task()
        st = {"session_id": "s", "errors": [], "structured": {"status": "completed"}}
        self.assertEqual(providers.classify(C.DEFAULTS, 0, st, "")[0], "ok")
        self.assertTrue(record.validate_structured({"status": "completed"}))
        complete = {k: [] for k in record.FINAL_SCHEMA["required"]}
        complete.update(status="completed", summary="", next_action="")
        self.assertFalse(record.validate_structured(complete))
        for override in ({"extra": ""}, {"commits": [1]}, {"tests": [{}]},
                         {"tests": [{"command": "", "result": "passed", "details": "", "extra": 1}]}):
            with self.subTest(override=override):
                self.assertTrue(record.validate_structured(dict(complete, **override)))

    def test_claude_api_key_source_disables_claude(self):
        self.add_task()
        self.add_task("second")
        o = self.orch()
        o.state.update(active="claude", switched_due_to=["5h"])
        o.save_state()
        self.set_codex(50)
        self.scenario({"claude": [{"kind": "ok", "api_key_source": "ANTHROPIC_API_KEY"}], "codex": [{"kind": "ok"}]})
        self.orch().run(max_runs=2)
        self.assertTrue(self.events("api_key_detected"))
        self.assertEqual([c["kind"] for c in self.calls()], ["claude", "codex"])

    def test_dry_run_runs_nothing(self):
        self.add_task()
        self.set_codex(93)
        o = self.orch(dry_run=True)
        self.assertEqual(o.run(), EXIT_OK)
        self.assertEqual(self.calls(), [])
        text = "\n".join(self.out)
        self.assertIn("would run claude", text)
        self.assertIn("would transfer ownership codex -> claude", text)

    def test_manual_override(self):
        self.add_task()
        o = self.orch()
        o.state["override"] = "claude"
        o.save_state()
        self.orch().run(once=True)
        self.assertEqual(self.calls()[0]["kind"], "claude")

    def test_single_orchestrator_ownership(self):
        self.add_task()
        first = self.orch()
        got, _ = first.lock.acquire({"pid": 1})
        self.assertTrue(got)
        try:
            self.assertEqual(self.orch().run(once=True), 2)
            self.assertEqual(self.calls(), [])
        finally:
            first.lock.release()

    def test_git_snapshot_porcelain_columns(self):
        from handoff import gitstate
        with open(os.path.join(self.repo, "AGENTS.md"), "a") as fh:
            fh.write("unstaged edit\n")
        os.makedirs(os.path.join(self.repo, ".handoff"), exist_ok=True)
        with open(os.path.join(self.repo, ".handoff", "tasks.json"), "w") as fh:
            fh.write("{}")
        git(self.repo, "add", ".handoff/tasks.json")
        git(self.repo, "commit", "-qm", "track tasks")
        with open(os.path.join(self.repo, ".handoff", "tasks.json"), "w") as fh:
            fh.write('{"x": 1}')
        snap = gitstate.snapshot(self.repo)
        self.assertEqual(snap["dirty"], [" M AGENTS.md"])
        self.assertEqual(snap["staged"], 0)

    def test_cli_lock_commands(self):
        from handoff import cli
        cfg, paths, _ = C.load(self.repo)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["-C", self.repo, "lock", "status"]), 0)
            self.assertEqual(cli.main(["-C", self.repo, "lock", "acquire", "game", "--owner", "codex"]), 0)
            self.assertEqual(cli.main(["-C", self.repo, "lock", "status"]), 0)
            self.assertEqual(cli.main(["-C", self.repo, "lock", "release", "game", "--owner", "codex"]), 0)
        self.assertIn("game:", out.getvalue())
        self.assertIsNone(locks.read(paths, "game"))

    # ----- operator terminals -----
    def term_setup(self, ready_after_launch=True, extra=None):
        flag = os.path.join(self.tmp, "ready.flag")
        launches = os.path.join(self.tmp, "launches.txt")
        cmd = f"echo launched >> {launches}" + (f"; touch {flag}" if ready_after_launch else "")
        cfg = {"terminals": {"host": {"command": cmd, "ready": f"test -f {flag}", "timeout_minutes": 1}},
               "terminal_launcher": ["sh", "-c", "{cmd}"]}
        cfg.update(extra or {})
        o = self.orch(cfg)
        git(self.repo, "add", "-f", ".handoff/config.json")
        git(self.repo, "commit", "-qm", "config")
        return o, flag, launches

    def launches(self, path):
        if not os.path.exists(path):
            return 0
        with open(path) as fh:
            return fh.read().count("launched")

    def test_terminal_opened_and_waited_before_provider(self):
        o, flag, launches = self.term_setup()
        self.add_task("live task", needs_terminal="host")
        clock = {"t": time.time()}
        o.clock = lambda: clock["t"]

        def sleeper(sec):
            time.sleep(0.2)
            clock["t"] += sec
        o.sleep = sleeper
        self.assertEqual(o.run(once=True), EXIT_OK)
        self.assertEqual(self.launches(launches), 1)
        self.assertTrue(self.events("terminal_ready"))
        p = self.calls()[0]["prompt"]
        self.assertIn("Operator terminal", p)
        self.assertIn("do not start, close or answer prompts", p)

    def test_terminal_already_ready_not_relaunched(self):
        o, flag, launches = self.term_setup()
        open(flag, "w").close()
        self.add_task("live task", needs_terminal="host")
        o.run(once=True)
        self.assertEqual(self.launches(launches), 0)
        self.assertEqual(len(self.calls()), 1)

    def test_terminal_timeout_blocks_without_provider_or_duplicate(self):
        o, flag, launches = self.term_setup(ready_after_launch=False)
        self.add_task("live task", needs_terminal="host")
        clock = {"t": time.time()}
        o.clock = lambda: clock["t"]

        def sleeper(sec):
            time.sleep(0.05)
            clock["t"] += sec
        o.sleep = sleeper
        self.assertEqual(o.run(once=True), 4)
        self.assertEqual(self.calls(), [])
        self.assertTrue(self.events("terminal_not_ready"))
        # Second attempt inside the timeout window waits instead of opening another host.
        clock["t"] -= 30
        o2 = self.orch({"terminals": {"host": {"command": "echo launched", "ready": f"test -f {flag}", "timeout_minutes": 1}},
                        "terminal_launcher": ["sh", "-c", "{cmd}"]})
        git(self.repo, "commit", "-qam", "same config")
        o2.clock, o2.sleep = o.clock, sleeper
        o2.run(once=True)
        self.assertEqual(self.launches(launches), 1)

    def test_terminal_refused_inside_provider_run(self):
        from handoff import terminals
        o, flag, launches = self.term_setup()
        os.environ["HANDOFF_PROVIDER"] = "codex"
        with self.assertRaises(terminals.TerminalError):
            terminals.ensure(o.cfg, o.paths, "host", log=o.log, out=self.out.append)
        self.assertEqual(self.launches(launches), 0)

    def test_terminal_refused_with_uncommitted_config(self):
        o, flag, launches = self.term_setup()
        with open(os.path.join(self.repo, ".handoff", "config.json"), "a") as fh:
            fh.write(" ")
        self.add_task("live task", needs_terminal="host")
        self.assertEqual(o.run(once=True), 4)
        self.assertEqual(self.launches(launches), 0)
        self.assertIn("uncommitted", self.events("terminal_blocked")[0]["detail"])

    def test_task_added_during_run_is_not_lost(self):
        self.add_task("first")
        o = self.orch()
        self.scenario({"codex": [{"kind": "ok"}]})
        TaskQueue(os.path.join(self.repo, ".handoff", "tasks.json")).add("added by another process")
        o.run(max_runs=5)
        q = TaskQueue(os.path.join(self.repo, ".handoff", "tasks.json"))
        self.assertEqual([t["status"] for t in q.tasks], ["completed", "completed"])

    def test_dependencies_and_priority(self):
        a = self.add_task("low", priority=5)
        b = self.add_task("high but blocked", priority=1, depends_on=[a["id"]])
        c = self.add_task("mid", priority=2)
        q = TaskQueue(os.path.join(self.repo, ".handoff", "tasks.json"))
        self.assertEqual(q.next()["id"], c["id"])
        q.update(c["id"], status="completed")
        self.assertEqual(q.next()["id"], a["id"])
        with self.assertRaises(Exception):
            q.next(b["id"])  # explicit --task still respects unfinished dependencies
        q.update(a["id"], status="completed")
        self.assertEqual(q.next()["id"], b["id"])
        self.assertEqual(q.next(b["id"])["id"], b["id"])


class TestParsing(unittest.TestCase):
    def test_codex_ratelimits_shape_from_live_probe(self):
        u = U.parse_codex_ratelimits(codex_payload(94, 15))
        self.assertEqual([w["name"] for w in u["windows"]], ["5h", "weekly"])
        self.assertEqual(U.max_used(u), 94)
        self.assertTrue(u["allowed"])
        u = U.parse_codex_ratelimits(dict(codex_payload(100), ordinaryUsageAllowed=False))
        self.assertFalse(u["allowed"])

    def test_claude_rate_event_shape_from_live_probe(self):
        info = {"status": "allowed", "resetsAt": 1798170600, "rateLimitType": "five_hour", "overageStatus": "rejected",
                "isUsingOverage": False, "unifiedWindows": {
                    "five_hour": {"utilization": 0.01, "resetsAt": 1798170600, "status": "allowed"},
                    "seven_day": {"utilization": 0, "resetsAt": 1798221600, "status": "allowed"}}}
        u = U.parse_claude_rate_event(info)
        self.assertEqual({w["name"]: w["used_pct"] for w in u["windows"]}, {"five_hour": 1.0, "seven_day": 0.0})
        self.assertTrue(u["allowed"])
        self.assertFalse(U.parse_claude_rate_event(dict(info, isUsingOverage=True))["allowed"])

    def test_classification(self):
        def cl(code, errors=(), stderr=""):
            return providers.classify(C.DEFAULTS, code, {"errors": list(errors), "structured": None}, stderr)[0]
        self.assertEqual(cl(1, ["workspace_owner_credits_depleted"]), "usage_limit")
        self.assertEqual(cl(1, ["workspace_member_usage_limit_reached"]), "usage_limit")
        self.assertEqual(cl(1, ["You've hit your usage limit. Try again at 4 PM."]), "usage_limit")
        self.assertEqual(cl(1, [], "Error: Not logged in. Please run /login"), "auth")
        self.assertEqual(cl(1, ["stream disconnected: 503"]), "transient")
        self.assertEqual(cl(1, [], "Error: session abc not found"), "session_missing")
        self.assertEqual(cl(1, [], "boom"), "crash")
        self.assertEqual(cl(0), "no_result")
        self.assertEqual(cl(-9), "crash")

    def test_threshold_validation(self):
        cfg = C.deep_merge(C.DEFAULTS, {"thresholds": {"return_below": 95}})
        self.assertTrue(C.validate(cfg))

    def test_codex_resume_command(self):
        p = providers.CodexProvider(C.DEFAULTS)
        cmd = p.build_cmd({"model": "m1", "effort": "low"}, "/s.json", "abc", "/r")
        self.assertIn('sandbox_workspace_write.writable_roots=["/r/.git"]', cmd)
        unicode_cmd = p.build_cmd({}, "/s.json", "abc", "/project 🚂")
        self.assertIn('sandbox_workspace_write.writable_roots=["/project 🚂/.git"]', unicode_cmd)
        self.assertEqual(cmd[:4], ["codex", "exec", "resume", "abc"])
        self.assertIn('sandbox_mode="workspace-write"', cmd)
        self.assertEqual(cmd[-1], "-")


if __name__ == "__main__":
    unittest.main()
