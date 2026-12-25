"""Provider adapters for Codex CLI and Claude Code behind one interface.

Each run is one non-interactive CLI invocation in its own process group. stdout events are
parsed live, every raw line is kept in the run's log directory, and the outcome is classified
deterministically: ok | usage_limit | auth | transient | session_missing | timeout |
interrupted | no_result | crash.
"""
import json
import os
import re
import signal
import subprocess
import threading
import time

from . import usage as usage_mod

API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY")

HINTS = {
    "usage_limit": "Provider quota exhausted. The orchestrator marks it unavailable until the reported reset and continues with the other provider.",
    "auth": "Login missing or expired. Run `codex login` or `claude auth login` interactively, then `handoff doctor`.",
    "transient": "Service or network error. Retried automatically; check connectivity if it repeats.",
    "session_missing": "Saved session could not be resumed (deleted, archived or from another machine). The next run starts a fresh session from the handoff record.",
    "timeout": "Run exceeded run_timeout_minutes and was interrupted. Split the task or raise the timeout.",
    "interrupted": "Run was interrupted (usage at the interrupt threshold or Ctrl+C). Work is preserved in the working tree.",
    "no_result": "Provider exited without the required final JSON. Treated as an unverified checkpoint; inspect stdout.jsonl.",
    "crash": "Provider process failed. Inspect stderr.txt and the last events in stdout.jsonl; try the command in cmd.json manually.",
}


def child_env(cfg, provider, task_id):
    env = dict(os.environ)
    if cfg.get("scrub_api_key_env", True):
        for var in API_KEY_VARS:
            env.pop(var, None)
    env["HANDOFF_PROVIDER"] = provider
    env["HANDOFF_TASK"] = task_id or ""
    return env


class RunResult(dict):
    """Plain dict with attribute access, so it serialises directly into logs."""
    __getattr__ = dict.get


class Provider:
    name = ""

    def __init__(self, cfg):
        self.cfg = cfg
        self.pcfg = cfg["providers"][self.name]
        self.binary = self.pcfg["binary"]

    # --- interface ---
    def version(self):
        try:
            p = subprocess.run([self.binary, "--version"], capture_output=True, text=True, timeout=20)
            return p.stdout.strip() or p.stderr.strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"unavailable: {exc}"

    def auth_check(self, env=None):
        raise NotImplementedError

    def read_usage(self, env=None):
        raise NotImplementedError

    def build_cmd(self, model_cfg, schema_path, session_id=None, repo=None):
        raise NotImplementedError

    def handle_event(self, msg, st):
        raise NotImplementedError

    def model_for(self, capability):
        models = self.pcfg.get("models", {})
        return models.get(capability) or models.get("development") or {}

    # --- execution ---
    def run(self, prompt, *, repo, capability, schema_path, log_dir, env, session_id=None,
            timeout_s=5400, on_event=None, should_interrupt=None, poll_s=5):
        os.makedirs(log_dir, exist_ok=True)
        model_cfg = self.model_for(capability)
        cmd = self.build_cmd(model_cfg, schema_path, session_id, repo)
        with open(os.path.join(log_dir, "prompt.md"), "w") as fh:
            fh.write(prompt)
        with open(os.path.join(log_dir, "cmd.json"), "w") as fh:
            json.dump({"argv": cmd, "cwd": repo, "provider": self.name, "capability": capability,
                       "model": model_cfg, "resume": session_id,
                       "scrubbed_env": [v for v in API_KEY_VARS if v in os.environ]}, fh, indent=2)
        st = {"session_id": session_id, "errors": [], "final_text": None, "structured": None,
              "usage": None, "tokens": None, "events": 0, "rejected": False, "api_key_source": None}
        start = time.time()
        stdout_path = os.path.join(log_dir, "stdout.jsonl")
        stderr_path = os.path.join(log_dir, "stderr.txt")
        try:
            with open(stderr_path, "w") as err_fh:
                proc = subprocess.Popen(cmd, cwd=repo, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=err_fh, text=True, start_new_session=True)
        except OSError as exc:
            return self._finish(st, None, start, log_dir, "crash", f"cannot start {self.binary}: {exc}")
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

        reasons = {}

        def reader():
            with open(stdout_path, "w") as out:
                for line in proc.stdout:
                    out.write(line)
                    out.flush()
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        st["errors"].append(line[:300])
                        continue
                    st["events"] += 1
                    try:
                        self.handle_event(msg, st)
                    except Exception as exc:  # parsing must never kill the run
                        st["errors"].append(f"event parse error: {exc}")
                    if on_event:
                        on_event(msg, st)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        last_poll = time.time()
        while proc.poll() is None:
            try:
                time.sleep(0.2)
            except KeyboardInterrupt:
                # The child runs in its own process group; forward a graceful stop and keep waiting.
                if "why" not in reasons:
                    reasons.update(why="interrupted", detail="operator interrupt")
                    self._interrupt(proc)
                continue
            if time.time() - start > timeout_s and "why" not in reasons:
                reasons["why"] = "timeout"
                self._interrupt(proc)
            if should_interrupt and time.time() - last_poll >= poll_s and "why" not in reasons:
                last_poll = time.time()
                why = should_interrupt(st)
                if why:
                    reasons["why"] = "interrupted"
                    reasons["detail"] = why
                    self._interrupt(proc)
        t.join(10)
        proc.stdout.close()
        return self._finish(st, proc.returncode, start, log_dir, reasons.get("why"), reasons.get("detail"))

    @staticmethod
    def _interrupt(proc, grace=30):
        """SIGINT the whole process group, escalate to SIGTERM/SIGKILL if it does not stop."""
        def escalate():
            for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
                if proc.poll() is not None:
                    return
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    return
                try:
                    proc.wait(wait)
                except subprocess.TimeoutExpired:
                    continue
        threading.Thread(target=escalate, daemon=True).start()

    def _finish(self, st, code, start, log_dir, forced=None, detail=None):
        stderr = ""
        try:
            with open(os.path.join(log_dir, "stderr.txt")) as fh:
                stderr = fh.read()[-4000:]
        except FileNotFoundError:
            pass
        outcome, matched = classify(self.cfg, code, st, stderr, forced)
        res = RunResult(
            provider=self.name, outcome=outcome, exit_code=code, session_id=st["session_id"],
            structured=st["structured"], final_text=(st["final_text"] or "")[-2000:],
            usage=st["usage"], tokens=st["tokens"], errors=st["errors"][-10:],
            matched=matched, detail=detail, hint=HINTS.get(outcome), duration_s=round(time.time() - start, 1),
            events=st["events"], stderr_tail=stderr[-800:], log_dir=log_dir,
            api_key_source=st.get("api_key_source"))
        with open(os.path.join(log_dir, "result.json"), "w") as fh:
            json.dump(res, fh, indent=2, default=str)
        return res


def classify(cfg, code, st, stderr, forced=None):
    """Return (outcome, evidence). Order matters: explicit signals before text patterns."""
    pats = {k: re.compile(v, re.I) for k, v in cfg["error_patterns"].items()}
    error_text = "\n".join(st["errors"]) + "\n" + (stderr if code not in (0, None) or st["errors"] else "")
    if forced in ("timeout", "interrupted"):
        return forced, forced
    if code == 0 and st.get("structured") is not None:
        return "ok", "structured result"
    if st.get("rejected"):
        return "usage_limit", "provider reported usage rejected"
    for kind in ("usage_limit", "auth", "session_missing", "transient"):
        m = pats[kind].search(error_text)
        if m:
            return kind, f"pattern {kind}: {m.group(0)!r}"
    if code == 0:
        return "no_result", "exit 0 without structured result"
    if code is not None and code < 0:
        return "crash", f"killed by signal {-code}"
    return "crash", f"exit code {code}"


def parse_structured_text(text):
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        val = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return val if isinstance(val, dict) and "status" in val else None


class CodexProvider(Provider):
    name = "codex"

    def auth_check(self, env=None):
        try:
            p = subprocess.run([self.binary, "login", "status"], capture_output=True, text=True, timeout=30, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"cannot run `{self.binary} login status`: {exc}"
        out = (p.stdout + p.stderr).strip()
        if p.returncode != 0 or "not logged in" in out.lower():
            return False, out or f"exit {p.returncode}"
        if "api key" in out.lower():
            return False, "Codex is logged in with an API key (paid usage). Log in with ChatGPT: `codex login`."
        return True, out.splitlines()[0] if out else "logged in"

    def read_usage(self, env=None):
        return usage_mod.codex_usage(self.binary, env=env)

    def build_cmd(self, model_cfg, schema_path, session_id=None, repo=None):
        cmd = [self.binary, "exec"]
        if session_id:
            cmd += ["resume", session_id]
        cmd += ["--json", "--output-schema", schema_path]
        args = iter(self.pcfg.get("args", []))
        for arg in args:
            # Resume only accepts the config equivalent of exec's sandbox flag.
            if session_id and arg in ("-s", "--sandbox"):
                cmd += ["-c", "sandbox_mode=" + json.dumps(next(args))]
            elif session_id and arg.startswith(("--sandbox=", "-s=")):
                cmd += ["-c", "sandbox_mode=" + json.dumps(arg.split("=", 1)[1])]
            else:
                cmd.append(arg)
        if repo and self.pcfg.get("git_writable", True):
            git_dir = os.path.join(os.path.abspath(repo), ".git")
            cmd += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps([git_dir], ensure_ascii=False)}"]
        if model_cfg.get("model"):
            cmd += ["-m", model_cfg["model"]]
        if model_cfg.get("effort"):
            cmd += ["--effort", model_cfg["effort"]]
        cmd.append("-")  # prompt from stdin
        return cmd

    def handle_event(self, msg, st):
        typ = msg.get("type", "")
        if typ == "thread.started":
            st["session_id"] = msg.get("thread_id") or st["session_id"]
        elif typ == "item.completed":
            item = msg.get("item") or {}
            if item.get("type") == "agent_message":
                st["final_text"] = item.get("text")
                parsed = parse_structured_text(item.get("text"))
                if parsed is not None:
                    st["structured"] = parsed
            elif item.get("type") == "error":
                st["errors"].append(item.get("message", json.dumps(item))[:500])
        elif typ == "turn.completed":
            st["tokens"] = msg.get("usage")
        elif typ == "turn.failed":
            st["errors"].append(((msg.get("error") or {}).get("message") or json.dumps(msg))[:500])
        elif typ == "error":
            st["errors"].append((msg.get("message") or json.dumps(msg))[:500])


class ClaudeProvider(Provider):
    name = "claude"

    def auth_check(self, env=None):
        try:
            p = subprocess.run([self.binary, "auth", "status"], capture_output=True, text=True, timeout=30, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"cannot run `{self.binary} auth status`: {exc}"
        try:
            info = json.loads(p.stdout)
        except json.JSONDecodeError:
            return False, f"unexpected auth status output: {(p.stdout + p.stderr)[:200]}"
        if not info.get("loggedIn"):
            return False, "not logged in"
        if info.get("authMethod") not in ("claude.ai", None):
            return False, f"authMethod {info.get('authMethod')!r} is not a subscription login; run `claude auth login`"
        return True, f"{info.get('authMethod')} ({info.get('subscriptionType', 'unknown plan')})"

    def read_usage(self, env=None):
        return usage_mod.claude_probe(self.binary, self.pcfg.get("probe_model", "haiku"), env=env)

    def build_cmd(self, model_cfg, schema_path, session_id=None, repo=None):
        with open(schema_path) as fh:
            schema = fh.read()
        cmd = [self.binary, "-p", "--output-format", "stream-json", "--verbose",
               "--json-schema", schema, *self.pcfg.get("args", [])]
        if session_id:
            cmd += ["--resume", session_id]
        if model_cfg.get("model"):
            cmd += ["--model", model_cfg["model"]]
        if model_cfg.get("effort"):
            cmd += ["--effort", model_cfg["effort"]]
        return cmd

    def handle_event(self, msg, st):
        typ = msg.get("type")
        if typ == "system" and msg.get("subtype") == "init":
            st["session_id"] = msg.get("session_id") or st["session_id"]
            st["api_key_source"] = msg.get("apiKeySource")
        elif typ == "rate_limit_event":
            u = usage_mod.parse_claude_rate_event(msg.get("rate_limit_info") or {})
            st["usage"] = u
            if u["allowed"] is False:
                st["rejected"] = True
        elif typ == "assistant":
            m = msg.get("message") or {}
            if msg.get("error"):
                st["errors"].append(f"assistant error: {msg.get('error')}")
            for block in m.get("content") or []:
                if block.get("type") == "text":
                    st["final_text"] = block.get("text")
        elif typ == "result":
            st["session_id"] = msg.get("session_id") or st["session_id"]
            st["tokens"] = msg.get("usage")
            if msg.get("is_error"):
                st["errors"].append(f"result {msg.get('subtype')}: {str(msg.get('result') or msg.get('errors'))[:500]}")
            if msg.get("structured_output") is not None:
                st["structured"] = msg["structured_output"]
            elif not msg.get("is_error"):
                st["structured"] = parse_structured_text(msg.get("result"))
            if msg.get("result"):
                st["final_text"] = str(msg.get("result"))


PROVIDERS = {"codex": CodexProvider, "claude": ClaudeProvider}


def get(cfg, name):
    return PROVIDERS[name](cfg)
