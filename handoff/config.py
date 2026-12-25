"""Configuration: built-in defaults deep-merged with <repo>/.handoff/config.json."""
import copy
import os

from . import store

STATE_DIRNAME = ".handoff"

DEFAULTS = {
    "primary": "codex",
    "secondary": "claude",
    # Percentages of the most-used applicable quota window.
    "thresholds": {
        "prepare": 85,        # ask the active provider to reach a safe checkpoint
        "switch": 90,         # switch at the next task boundary
        "return_below": 30,   # windows that forced a switch must fall below this to return
        "interrupt": 98,      # gracefully interrupt a running turn (SIGINT)
    },
    "poll_seconds": 120,                 # usage polling while a provider runs
    "claude_usage_max_age_minutes": 30,  # cached Claude usage older than this is stale
    "claude_probe": True,                # allow a tiny Claude call to refresh stale usage
    "on_all_exhausted": "wait",          # "wait" for the earliest known reset, or "stop"
    "max_wait_hours": 8,
    "unknown_reset_recheck_minutes": 60, # when a limit hits with no reset time
    "run_timeout_minutes": 90,
    "max_runs": 20,                      # provider invocations per `handoff run`
    "max_task_attempts": 3,              # failed/crashed runs before a task is marked failed
    "max_transient_retries": 2,
    "context_docs": [],                  # repo-relative docs every provider should consult
    "hooks": {
        "pre_run": [],                   # shell commands before each provider run
        "pre_handoff": [],               # shell commands before ownership changes provider
    },
    # Operator terminals opened before tasks that need a human-attended process, e.g.
    # {"host": {"command": "python3 -m src.bridge host --launch", "ready": "scripts/game-state --ready",
    #           "timeout_minutes": 20}}
    "terminals": {},
    "terminal_launcher": None,           # argv template with "{cmd}"; auto: konsole, gnome-terminal, xterm
    # Exclusive resources, e.g. {"game": {"on_park": ["python3 -m src.bridge status"]}}
    "resources": {},
    "git": {
        "auto_push": False,              # push agent-made commits with a normal push if ahead
        "remote": "origin",
    },
    "scrub_api_key_env": True,           # never let a child process fall back to paid API keys
    "error_patterns": {
        "usage_limit": r"usage[ _]limit|workspace_(owner|member)_credits_depleted|included usage is exhausted|hit your .{0,20}limit|limit reached|rate.?limit|quota|out of (credits|usage)|try again (at|in)|upgrade to|\b429\b",
        "auth": r"not logged in|please (run )?.{0,20}log ?in|login required|unauthori[sz]ed|\b401\b|\b403\b|authentication|invalid (api )?key|token (has )?expired",
        "transient": r"overloaded|\b50[0234]\b|\b529\b|timed? ?out|econnreset|enotfound|network|stream (disconnected|error)|connection (reset|refused|closed)|temporarily unavailable",
        "session_missing": r"(session|thread|conversation).{0,40}(not found|no such|does not exist|unknown)|no conversation found",
    },
    "providers": {
        "codex": {
            "binary": "codex",
            "args": ["-s", "workspace-write", "-c", "approval_policy=\"never\""],
            "git_writable": True,  # add <repo>/.git to sandbox writable_roots so agents can commit
            "models": {
                "research": {"model": None, "effort": "high"},
                "development": {"model": None, "effort": "medium"},
                "routine": {"model": None, "effort": "low"},
            },
        },
        "claude": {
            "binary": "claude",
            "args": ["--permission-mode", "auto"],
            "probe_model": "haiku",
            "models": {
                "research": {"model": "opus", "effort": "high"},
                "development": {"model": "sonnet", "effort": "medium"},
                "routine": {"model": "haiku", "effort": "low"},
            },
        },
    },
}


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for key, val in (over or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


class Paths:
    def __init__(self, repo):
        self.repo = os.path.abspath(repo)
        self.root = os.path.join(self.repo, STATE_DIRNAME)
        self.config = os.path.join(self.root, "config.json")
        self.tasks = os.path.join(self.root, "tasks.json")
        self.record = os.path.join(self.root, "handoff.json")
        self.run = os.path.join(self.root, "run")
        self.state = os.path.join(self.run, "state.json")
        self.events = os.path.join(self.run, "events.jsonl")
        self.history = os.path.join(self.run, "handoff-history.jsonl")
        self.logs = os.path.join(self.run, "logs")
        self.locks = os.path.join(self.run, "locks")
        self.orchestrator_lock = os.path.join(self.run, "orchestrator.lock")
        self.usage_override = os.path.join(self.run, "usage_override.json")
        self.schema = os.path.join(self.run, "final_schema.json")


def load(repo):
    paths = Paths(repo)
    user = store.read_json(paths.config, {}) or {}
    cfg = deep_merge(DEFAULTS, user)
    problems = validate(cfg)
    return cfg, paths, problems


def validate(cfg):
    problems = []
    t = cfg["thresholds"]
    if not (0 <= t["return_below"] < t["prepare"] <= t["switch"] <= t["interrupt"] <= 100):
        problems.append("thresholds must satisfy 0 <= return_below < prepare <= switch <= interrupt <= 100")
    for key in ("primary", "secondary"):
        if cfg[key] not in cfg["providers"]:
            problems.append(f"{key} provider {cfg[key]!r} is not configured")
    if cfg["primary"] == cfg["secondary"]:
        problems.append("primary and secondary providers must differ")
    if cfg["on_all_exhausted"] not in ("wait", "stop"):
        problems.append("on_all_exhausted must be 'wait' or 'stop'")
    return problems
