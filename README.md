# agent-handoff-orchestrator

A small, deterministic tool that runs **Codex CLI** (primary) and **Claude Code** (secondary) non-interactively against any local Git repository. It switches between them automatically as subscription usage limits approach, and switches back when Codex resets. Context passes between them through a concise structured handoff record and a shared task queue, not through transcripts.

- Uses your existing logged-in subscriptions. API-key variables are removed from provider processes. A run served by an API key, paid overage or a Codex reset credit is never used deliberately.
- Python 3 standard library only, no services or databases. All state lives in `<repo>/.handoff/`.
- Neither assistant needs to know how the tool works. Each one sees an ordinary task prompt and follows the repository's own `AGENTS.md`.

See [docs/DESIGN.md](docs/DESIGN.md) for the verified provider interfaces, architecture, limitations and recommended next features, and [docs/CODEX_RESUME.md](docs/CODEX_RESUME.md) for the steps to take when Codex resets.

## Setup

```sh
ln -s ~/Projects/agent-handoff-orchestrator/bin/handoff ~/.local/bin/handoff   # once
cd /path/to/your/repo
handoff init      # creates .handoff/, and CLAUDE.md -> "@AGENTS.md" if CLAUDE.md is absent
handoff doctor    # versions, logins, usage interfaces, git state; every FAIL prints a fix
```

Prerequisites: `codex login` (ChatGPT) and `claude auth login` (claude.ai), both done interactively, once.

`AGENTS.md` is the single shared instruction file. Codex reads it natively. `CLAUDE.md` holds only `@AGENTS.md` plus any Claude-specific notes. Put durable project knowledge in your existing docs and list them in `context_docs`, so prompts reference them by path.

## Daily use

```sh
handoff task add "Objective ..." -c development -p 2 -a "acceptance 1" -t "python3 -m unittest -v" -f src/x.py
handoff run --dry-run      # shows the provider decision and the exact prompt; runs nothing
handoff run                # the automated workflow (Ctrl+C stops gracefully)
handoff status             # active provider, current task, usage, locks, last run
```

| Command | Purpose |
|---|---|
| `handoff run [--once] [--max-runs N] [--task T3] [--provider codex\|claude] [--dry-run] [--usage-file F]` | Start the loop |
| `handoff status [--refresh] [--json]` | Show the active provider, current task and usage |
| `handoff usage [--probe]` | Live Codex usage. `--probe` makes one tiny Claude call to refresh Claude's figures |
| `handoff use codex\|claude\|auto [--clear-unavailable]` | Manual provider override, persisted until `use auto` |
| `handoff task add\|list [--all]\|show T1\|set T1 status=pending priority=1` | Task queue |
| `handoff lock acquire\|release\|status NAME [--note ...] [--pid PID]` | Exclusive resources such as a live game session |
| `handoff terminal [NAME] [--list] [--force] [--no-wait]` | Open a configured operator terminal and wait for its readiness check |
| `handoff record` | Print the latest handoff record |
| `handoff metrics` | Switches, reasons, completion rates, prompt sizes, recovery problems |
| `handoff doctor [--probe]` | Diagnostics |

Task capabilities choose the model tier. `research` uses high effort (Codex default model, Claude `opus`). `development` uses medium (`sonnet`). `routine` uses low (`haiku`). Everything is configurable.

## How switching works

Before each run the orchestrator reads usage:

- **Codex:** official App Server `account/rateLimits/read`, covering every window (5h, weekly) and `ordinaryUsageAllowed`.
- **Claude:** the `rate_limit_event` from its last run, which includes utilization, reset time and overage status. When that reading is stale at a switch decision, one minimal probe call refreshes it.

| Usage of the most-used window | Effect |
|---|---|
| >= `prepare` (85) | The prompt asks the provider to stop at the next safe checkpoint |
| >= `switch` (90) | The next run goes to the other provider (switching happens only between runs) |
| >= `interrupt` (98) during a run | Graceful SIGINT. Work stays in the tree and the task is marked interrupted |
| Windows that forced the switch < `return_below` (30) | Return to Codex at the next run boundary (hysteresis) |

If a provider unexpectedly hits a limit mid-run, the error is classified as `usage_limit`. The provider is then marked unavailable until the reported reset, and the task is checkpointed with an orchestrator-reconstructed record that is labelled *unverified*. The other provider continues. If both providers are unavailable, the orchestrator waits for the earliest known reset (`on_all_exhausted: "wait"`, capped at `max_wait_hours`) or stops (`"stop"`, exit code 3).

Each provider keeps its own session ID per task. On returning to a task it resumes that session, and the prompt lists commits and handoff notes made since its last turn so it reconciles first. If a resume fails, a fresh session starts from the handoff record.

## Configuration (`.handoff/config.json`)

Only overrides are needed. Defaults are in `handoff/config.py`.

```json
{
  "thresholds": {"prepare": 85, "switch": 90, "return_below": 30, "interrupt": 98},
  "context_docs": ["README.md", "docs/HANDOFF.md", "docs/HYPOTHESES.md"],
  "on_all_exhausted": "wait",
  "git": {"auto_push": false},
  "hooks": {"pre_run": [], "pre_handoff": []},
  "resources": {"game": {"on_park": ["python3 -m src.bridge status"]}},
  "providers": {
    "codex":  {"models": {"research": {"model": null, "effort": "high"}}},
    "claude": {"args": ["--permission-mode", "auto"], "models": {"development": {"model": "sonnet", "effort": "medium"}}}
  }
}
```

- `git.auto_push`: after a successful run, the orchestrator pushes agent-made commits with a normal push (never forced) and verifies the remote tip. Leave this off when the project's own commit helper pushes. It exists because the Codex sandbox has no network access by default.
- `providers.codex.git_writable` (default true): adds `<repo>/.git` to the Codex sandbox's writable roots so agents can commit. Without it, `workspace-write` makes `.git` read-only.
- `providers.*.args`: the permission and sandbox flags. They are the main safety lever, so review them for each project.

## Simulated usage (testing without spending quota)

Put a file at `.handoff/run/usage_override.json`, or pass `--usage-file`:

```json
{"codex": {"windows": [{"name": "5h", "used_pct": 92}]}, "claude": {"windows": [{"name": "five_hour", "used_pct": 10}]}}
```

Simulated values replace real readings, including the mid-run interrupt check, and are never cached. Delete the file to return to real readings.

## Exclusive resources (game testing)

An agent runs `handoff lock acquire game --note "..."` before controlling a shared resource and `handoff lock release game --note "<state>"` after. Ownership comes from the environment the orchestrator sets for the provider process. If a run ends while its provider still holds a lock, the orchestrator runs that resource's `on_park` hooks (for example: release inputs, record state), stores their output in the lock and in the handoff record, and parks the lock. Only then can the next provider take it. A lock acquired with `--pid` (a detached deterministic experiment) is never parked while that process lives. Such experiments must detach completely (`setsid`, with stdin, stdout and stderr redirected) so they do not hold the provider's pipes open.

## Operator terminals (human-attended processes)

Some steps need a process the operator runs and answers in person, such as a guarded game host. Configure it once:

```json
"terminals": {"host": {"command": "python3 -m src.bridge host --launch", "ready": "scripts/game-state --ready", "timeout_minutes": 20}}
```

Then mark the task with `handoff task add "..." --terminal host`, or `handoff task set T2 needs_terminal=host`. Before running that task, `handoff run` does the following:

- If the `ready` command already succeeds, it uses the running process as it is.
- Otherwise it opens `command` in a new terminal window (konsole, gnome-terminal or xterm; override with `terminal_launcher`), then waits up to `timeout_minutes` for `ready` to exit 0 while you answer the prompts in that window.
- If `ready` never succeeds, it stops without running a provider (exit code 4).

The provider's prompt says the terminal belongs to the operator. You can also open one by hand with `handoff terminal host`.

Safeguards:

- The command refuses to run inside a provider run, so agents cannot open terminals.
- It refuses while `.handoff/config.json` is untracked or has uncommitted changes, so an unreviewed edit can't change a command that runs outside any sandbox.
- It never opens a second copy while one is ready or an earlier launch is still within its timeout. Use `--force` to relaunch anyway.

## Diagnostics and troubleshooting

Every run writes `.handoff/run/logs/<time>-<provider>-<task>/` containing:

- `cmd.json`: the exact argv, model and resume ID
- `prompt.md`
- `stdout.jsonl`: raw provider events
- `stderr.txt`
- `result.json`: the outcome, the evidence that matched, a hint, tokens and usage

`.handoff/run/events.jsonl` logs every decision, switch, hook, lock and run. `handoff status` names the last log directory.

| Symptom | Likely cause and fix |
|---|---|
| `codex usage ... unavailable` in doctor | Codex too old or App Server changed. Run `codex app-server generate-json-schema --out DIR` and check that `account/rateLimits/read` exists. Without it, switching relies on run errors only |
| `claude usage: unknown` | No Claude run has been observed yet. Run `handoff doctor --probe` (one tiny call) |
| Outcome `auth` | Log in again interactively (`codex login`, `claude auth login`), then `handoff use auto --clear-unavailable` |
| Outcome `no_result` | The provider exited without the final JSON. Read the end of `stdout.jsonl`. Repeated cases suggest the task is too large or the schema was rejected |
| Outcome `crash` | Read `stderr.txt`, then re-run the argv from `cmd.json` by hand |
| Outcome `session_missing` | The saved session was deleted or archived. Recovery is automatic (fresh session) |
| A provider reports `blocked` with "sandbox"/"read-only" | Adjust `providers.<name>.args`. See `git_writable` above |
| Commits stay unpushed | The Codex sandbox has no network. Enable `git.auto_push` or push with the project's helper |
| `api_key_detected` event | An API key or helper served Claude. Remove it; Claude stays disabled until `handoff use auto --clear-unavailable` |
| "another orchestrator already owns this repository" | Another `handoff run` is active (see `handoff status`). The lock is released automatically if that process dies |
| Repeated `usage_limit` but usage looks low | Burst rate limiting, not quota. Tune `error_patterns.usage_limit` and check `result.json` → `matched` |
| "needs terminal ...: not ready after N min" | The readiness check never passed. Answer the prompts in the opened window or fix the error shown there, then run again (no duplicate window opens within the timeout) |
| "config.json ... uncommitted changes" when opening a terminal | Review `git diff .handoff/config.json`, then commit it |
| Corrupt state files | They are moved aside as `*.corrupt-<time>` and logged as `corrupt_file`. Inspect them, then delete |

## Tests

```sh
python3 -m unittest -v     # 43 scenario and parser tests against fake CLIs, ~15 s, no quota used
```
