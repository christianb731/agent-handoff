#!/usr/bin/env python3
"""Fake `codex` / `claude` CLI emitting the same event shapes as the real tools.

Behaviour per invocation comes from $FAKE_DIR/scenario.json: {"codex": [step, ...], "claude": [...]}.
Steps are consumed in order (the last one repeats). Each invocation is logged to
$FAKE_DIR/calls.jsonl with argv, stdin and selected environment variables.

step keys: kind = ok | usage_limit | auth_error | crash | transient | session_missing |
                  no_result | raise_usage | hang
           status (ok), write {path: text}, commit (bool), lock (name), lock_pid (bool),
           api_key_source (claude), util (claude utilization 0..1)
"""
import json
import os
import subprocess
import sys
import time

KIND = os.path.basename(sys.argv[0])
FAKE = os.environ["FAKE_DIR"]


def jdump(o):
    print(json.dumps(o), flush=True)


def next_step():
    scen = json.load(open(os.path.join(FAKE, "scenario.json"))).get(KIND, [{"kind": "ok"}])
    ctr = os.path.join(FAKE, f"{KIND}.count")
    n = int(open(ctr).read()) if os.path.exists(ctr) else 0
    open(ctr, "w").write(str(n + 1))
    return scen[min(n, len(scen) - 1)] if scen else {"kind": "ok"}


def final(status="completed", **kw):
    d = {"status": status, "summary": kw.get("summary", f"fake {KIND} {status}"), "completed_work": kw.get("completed_work", ["did part A"]),
         "verified_findings": [], "failed_approaches": kw.get("failed_approaches", []),
         "tests": [{"command": "python3 -m unittest", "result": "passed", "details": ""}],
         "relevant_files": [], "outstanding_issues": [], "next_action": kw.get("next_action", "do part B"), "commits": []}
    return d


def do_work(step):
    for path, text in (step.get("write") or {}).items():
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a") as fh:
            fh.write(text)
    if step.get("commit"):
        subprocess.run(["git", "add", "-A", "."], check=True, capture_output=True)
        subprocess.run(["git", "reset", "-q", "--", ".handoff"], capture_output=True)
        subprocess.run(["git", "commit", "-qm", f"fake {KIND} work"], check=True, capture_output=True)
    if step.get("lock"):
        cmd = ["handoff", "lock", "acquire", step["lock"], "--note", "match paused"]
        if step.get("lock_pid"):
            bg = subprocess.Popen(["sleep", "30"], start_new_session=True, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            open(os.path.join(FAKE, "bg.pid"), "w").write(str(bg.pid))
            cmd += ["--pid", str(bg.pid)]
        subprocess.run(cmd, check=True, capture_output=True)


def main():
    args = sys.argv[1:]
    if args[:1] == ["--version"]:
        print(f"fake-{KIND} 0.0")
        return 0
    if KIND == "codex" and args[:2] == ["login", "status"]:
        if os.path.exists(os.path.join(FAKE, "codex.noauth")):
            print("Not logged in")
            return 1
        print("Logged in using ChatGPT")
        return 0
    if KIND == "claude" and args[:2] == ["auth", "status"]:
        ok = not os.path.exists(os.path.join(FAKE, "claude.noauth"))
        jdump({"loggedIn": ok, "authMethod": "claude.ai" if ok else None, "subscriptionType": "pro"})
        return 0
    if KIND == "codex" and args[:1] == ["app-server"]:
        usage = json.load(open(os.path.join(FAKE, "codex_usage.json")))
        for line in iter(sys.stdin.readline, ""):
            msg = json.loads(line)
            if msg.get("id") == 1:
                jdump({"id": 1, "result": {"userAgent": "fake"}})
            elif msg.get("method") == "account/rateLimits/read":
                jdump({"id": msg["id"], "result": usage})
        return 0

    prompt = sys.stdin.read()
    step = next_step()
    with open(os.path.join(FAKE, "calls.jsonl"), "a") as fh:
        fh.write(json.dumps({"kind": KIND, "argv": args, "prompt": prompt, "step": step,
                             "env_api_key": "ANTHROPIC_API_KEY" in os.environ or "OPENAI_API_KEY" in os.environ,
                             "env_provider": os.environ.get("HANDOFF_PROVIDER")}) + "\n")
    resume = None
    if KIND == "codex" and "resume" in args:
        resume = args[args.index("resume") + 1]
    if KIND == "claude" and "--resume" in args:
        resume = args[args.index("--resume") + 1]
    sid = resume or f"{KIND}-session-{int(time.time() * 1000) % 100000}"
    kind = step.get("kind", "ok")

    if kind == "session_missing" and resume:
        msg = f"Error: session {resume} not found"
        if KIND == "codex":
            jdump({"type": "error", "message": msg})
        else:
            print(msg, file=sys.stderr)
        return 1
    if kind == "crash":
        print("Segmentation fault (simulated)", file=sys.stderr)
        return 139 if step.get("exit") is None else step["exit"]

    # Session start event.
    if KIND == "codex":
        jdump({"type": "thread.started", "thread_id": sid})
        jdump({"type": "turn.started"})
    else:
        jdump({"type": "system", "subtype": "init", "session_id": sid,
               "apiKeySource": step.get("api_key_source", "none")})
        util = step.get("util", 0.2)
        status = "rejected" if kind == "usage_limit" else "allowed"
        jdump({"type": "rate_limit_event", "rate_limit_info": {
            "status": status, "resetsAt": int(time.time()) + 3600, "rateLimitType": "five_hour",
            "overageStatus": "rejected", "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"utilization": 1.0 if kind == "usage_limit" else util,
                                             "resetsAt": int(time.time()) + 3600, "status": status},
                               "seven_day": {"utilization": 0.1, "resetsAt": int(time.time()) + 86400, "status": "allowed"}}}})

    do_work(step)

    if kind == "raise_usage":
        json.dump({KIND: {"windows": [{"name": "5h", "used_pct": 99}]}}, open(os.path.join(FAKE, "usage_override.json"), "w"))
        kind = "hang"
    if kind == "hang":
        time.sleep(step.get("seconds", 60))
        return 0
    if kind == "usage_limit":
        if KIND == "codex":
            jdump({"type": "turn.failed", "error": {"message": step.get("message", "You've hit your usage limit.")}})
            return 1
        jdump({"type": "assistant", "message": {"content": [{"type": "text", "text": "Claude usage limit reached"}]}, "error": "rate_limit"})
        jdump({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": sid,
               "result": "Claude AI usage limit reached|1798170600"})
        return 1
    if kind == "auth_error":
        print("Error: Not logged in. Please run /login", file=sys.stderr)
        return 1
    if kind == "transient":
        if KIND == "codex":
            jdump({"type": "error", "message": "stream disconnected before completion: 503 Service Unavailable"})
        else:
            jdump({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": sid,
                   "result": "API Error: 529 overloaded_error"})
        return 1

    result = None if kind == "no_result" else final(step.get("status", "completed"),
                                                     failed_approaches=step.get("failed_approaches", []))
    if "overrides" in step:
        result.update(step["overrides"])
    text = "I made changes but forgot the JSON." if result is None else json.dumps(result)
    if KIND == "codex":
        jdump({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": text}})
        jdump({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 10}})
    else:
        jdump({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
        jdump({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": text,
               "structured_output": result, "usage": {"input_tokens": 100, "output_tokens": 10}})
    return 0


sys.exit(main())
