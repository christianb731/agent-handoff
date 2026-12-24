"""Usage snapshots from supported provider interfaces.

Codex: the official App Server (`codex app-server`, stdio JSON-RPC) `account/rateLimits/read`.
Claude Code: `rate_limit_event` messages in `claude -p --output-format stream-json` output.
There is no standalone Claude usage query, so the last observed event is cached and, when
stale, refreshed with a minimal probe call (configurable). Nothing here reads credentials,
calls private endpoints or consumes reset credits.
"""
import json
import os
import queue
import subprocess
import threading
import time

from . import store


def make(provider, windows, allowed=None, source="", error=None, extra=None, observed_at=None):
    return {"provider": provider, "windows": windows, "allowed": allowed, "source": source,
            "error": error, "extra": extra or {}, "observed_at": observed_at or time.time()}


def max_used(u):
    vals = [w["used_pct"] for w in (u or {}).get("windows", []) if w.get("used_pct") is not None]
    return max(vals) if vals else None


def windows_at_or_above(u, pct):
    return [w["name"] for w in (u or {}).get("windows", []) if (w.get("used_pct") or 0) >= pct]


def earliest_reset(u, names=None):
    resets = [w["resets_at"] for w in (u or {}).get("windows", [])
              if w.get("resets_at") and (names is None or w["name"] in names)]
    return min(resets) if resets else None


def describe(u):
    if not u:
        return "unknown"
    if u.get("error") and not u.get("windows"):
        return f"unavailable ({u['error']})"
    parts = []
    for w in u.get("windows", []):
        reset = ""
        if w.get("resets_at"):
            mins = max(0, int((w["resets_at"] - time.time()) / 60))
            reset = f" resets in {mins // 60}h{mins % 60:02d}m"
        parts.append(f"{w['name']} {w['used_pct']:.0f}%{reset}")
    age = int((time.time() - u.get("observed_at", time.time())) / 60)
    flag = "" if u.get("allowed") is not False else " BLOCKED"
    return f"{', '.join(parts) or 'no windows'}{flag} [{u.get('source')}, {age}m old]"


# ---------- Codex ----------

def _window_label(mins, fallback):
    if not mins:
        return fallback
    if mins % 1440 == 0:
        return "weekly" if mins == 10080 else f"{mins // 1440}d"
    return f"{mins // 60}h" if mins % 60 == 0 else f"{mins}m"


def parse_codex_ratelimits(result):
    buckets = result.get("rateLimitsByLimitId") or {}
    if not buckets and result.get("rateLimits"):
        buckets = {result["rateLimits"].get("limitId") or "codex": result["rateLimits"]}
    windows, blocked = [], False
    extra = {}
    for limit_id, snap in buckets.items():
        for slot in ("primary", "secondary"):
            w = snap.get(slot)
            if not w:
                continue
            label = _window_label(w.get("windowDurationMins"), slot)
            name = label if limit_id == "codex" else f"{limit_id}:{label}"
            windows.append({"name": name, "used_pct": float(w.get("usedPercent", 0)),
                            "resets_at": w.get("resetsAt"), "duration_mins": w.get("windowDurationMins")})
        if snap.get("rateLimitReachedType") or snap.get("spendControlReached"):
            blocked = True
        credits = snap.get("credits") or {}
        if credits.get("hasCredits") or credits.get("unlimited"):
            extra["credits_present"] = True  # never used deliberately; thresholds switch first
        extra.setdefault("plan", snap.get("planType"))
    allowed = result.get("ordinaryUsageAllowed")
    if blocked:
        allowed = False
    return make("codex", windows, allowed, "codex app-server account/rateLimits/read", extra=extra)


def codex_usage(binary="codex", timeout=25, env=None):
    try:
        proc = subprocess.Popen([binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env=env)
    except OSError as exc:
        return make("codex", [], None, "codex app-server", error=f"cannot start {binary}: {exc}")
    try:
        def send(obj):
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()
        send({"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "handoff", "version": "0.1"}}})
        send({"method": "initialized"})
        send({"method": "account/rateLimits/read", "id": 2})
        lines = queue.Queue()

        def pump():  # a thread, because select() on a buffered pipe can miss already-buffered lines
            for ln in iter(proc.stdout.readline, ""):
                lines.put(ln)
            lines.put(None)
        threading.Thread(target=pump, daemon=True).start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.time()))
            except queue.Empty:
                break
            if line is None:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == 2:
                if msg.get("error"):
                    err = msg["error"].get("message", str(msg["error"]))
                    return make("codex", [], None, "codex app-server", error=f"rateLimits/read error: {err}")
                return parse_codex_ratelimits(msg.get("result") or {})
        stderr = ""
        if proc.poll() is not None:
            stderr = (proc.stderr.read() or "")[-300:]
        return make("codex", [], None, "codex app-server",
                    error=f"no rateLimits/read response within {timeout}s {stderr}".strip())
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        for fh in (proc.stdout, proc.stderr):
            try:
                fh.close()
            except OSError:
                pass


# ---------- Claude ----------

def parse_claude_rate_event(info):
    windows = []
    allowed = True
    for name, w in (info.get("unifiedWindows") or {}).items():
        util = w.get("utilization")
        if util is None:
            continue
        pct = float(util) * 100 if float(util) <= 1.0 else float(util)
        windows.append({"name": name, "used_pct": round(pct, 1), "resets_at": w.get("resetsAt")})
        if w.get("status") == "rejected":
            allowed = False
    if not windows and info.get("rateLimitType"):
        pct = info.get("utilization")
        windows.append({"name": info["rateLimitType"], "used_pct": float(pct) * 100 if pct is not None else 0.0,
                        "resets_at": info.get("resetsAt")})
    if info.get("status") == "rejected":
        allowed = False
    extra = {"overageStatus": info.get("overageStatus"), "isUsingOverage": info.get("isUsingOverage")}
    if info.get("isUsingOverage"):
        allowed = False  # never continue on paid overage
    return make("claude", windows, allowed, "claude stream-json rate_limit_event", extra=extra)


def claude_probe(binary="claude", model="haiku", timeout=90, env=None, cwd=None):
    """Smallest supported call that yields a rate_limit_event. Costs a tiny amount of quota."""
    cmd = [binary, "-p", "Reply with OK.", "--model", model, "--output-format", "stream-json",
           "--verbose", "--no-session-persistence", "--tools", ""]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return make("claude", [], None, "claude probe", error=str(exc))
    found = None
    for line in p.stdout.splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("type") == "rate_limit_event":
            found = parse_claude_rate_event(msg.get("rate_limit_info") or {})
    if found:
        found["source"] = "claude probe rate_limit_event"
        return found
    return make("claude", [], None, "claude probe",
                error=f"no rate_limit_event (exit {p.returncode}) {p.stderr[-300:]}".strip())


# ---------- overrides for simulation ----------

def load_override(path, provider):
    """Simulated usage: {"codex": {"windows": [{"name": "5h", "used_pct": 92, "resets_at": 0}], "allowed": true}}"""
    if not path or not os.path.exists(path):
        return None
    data = store.read_json(path, {}) or {}
    if provider not in data:
        return None
    spec = data[provider]
    windows = [{"name": w.get("name", "window"), "used_pct": float(w.get("used_pct", 0)),
                "resets_at": w.get("resets_at")} for w in spec.get("windows", [])]
    return make(provider, windows, spec.get("allowed", True), f"override {os.path.basename(path)}",
                error=spec.get("error"))
