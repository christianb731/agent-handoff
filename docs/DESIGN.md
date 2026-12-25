# Design, verified interfaces and limitations

Written 24 December 2026 by Claude Code (Opus 5.5) while Codex was at 95% of its 5-hour window. Intended for review by Codex: everything here was checked against the installed CLIs unless marked otherwise.

## 1. Environment investigated

| Item | Finding |
|---|---|
| Codex CLI | `codex-cli 0.180.0`, ChatGPT login (Plus). No API key variables set |
| Claude Code | `2.1.352`, claude.ai login (Pro). `apiKeySource: none`. Org-level overage disabled (`overageDisabledReason: org_level_disabled`) |
| Runtime | Python 3.13, Git, Linux |
| Existing workflow (SMB4RTTS) | `AGENTS.md` (Codex-centric model table), `agents/*.toml` Codex roles, `scripts/milestone` (focused commit + verified push), `docs/HANDOFF.md`, ledger and hypotheses docs, live-bridge state in `artifacts/private/bridge/current.json`. Untouched by this work |

### Codex usage: official App Server, verified live

`codex app-server` (stdio JSON-RPC): `initialize` → `initialized` → `account/rateLimits/read`. Real response shape:

```json
{"ordinaryUsageAllowed": true,
 "rateLimitsByLimitId": {"codex": {"primary": {"usedPercent": 94, "windowDurationMins": 300, "resetsAt": 1798164752},
                                   "secondary": {"usedPercent": 15, "windowDurationMins": 10080, "resetsAt": 1798751552},
                                   "credits": {"hasCredits": false}, "planType": "plus", "rateLimitReachedType": null}}}
```

- Every bucket and window is evaluated. `ordinaryUsageAllowed == false`, `rateLimitReachedType` or `spendControlReached` means blocked.
- `account/rateLimits/updated` exists as a server notification. It is not used, because a one-shot read costs about 0.5 s and needs no long-lived daemon.
- `account/rateLimitResetCredit/consume` exists and is **never** called.
- Schema obtained with `codex app-server generate-json-schema --out DIR`. Re-run it after Codex upgrades.

### Codex execution: verified live

- `codex exec --json --output-schema FILE [-m MODEL] [--effort LEVEL] -`, with the prompt on stdin. Events: `thread.started{thread_id}`, `turn.started`, `item.completed{item: agent_message|command_execution|...}`, `turn.completed{usage}`, `turn.failed{error.message}`, `error{message}`.
- Resume: `codex exec resume <thread_id> ...`. `resume` does not accept `-s`, so the adapter translates it to `-c sandbox_mode="..."`.
- **Sandbox finding (live test):** `workspace-write` keeps `.git` read-only, so `git add` fails with "Command denied by sandbox". `-c sandbox_workspace_write.writable_roots=["<repo>/.git"]` fixes it. I verified this with `codex sandbox` (no model usage), and the adapter adds it by default (`git_writable`). The sandbox also has no network, so pushes from inside Codex fail. Use `git.auto_push` or the project helper.
- Usage-limit error text is taken from public reports ("You've hit your usage limit…") and was **not** observed live (that would mean exhausting the subscription). Patterns are configurable, and `result.json` records which pattern matched.

### Claude Code: verified live

- `claude -p --output-format stream-json --verbose --json-schema '<schema>' [--resume ID] [--model M] [--effort E]`, with the prompt on stdin. Events: `system/init{session_id, apiKeySource}`, `assistant`, `user`, `rate_limit_event`, `result{session_id, is_error, structured_output, usage}`.
- `rate_limit_event.rate_limit_info`: `status` (`allowed` | `allowed_warning` | `rejected`), `unifiedWindows.{five_hour,seven_day}.{utilization 0..1, resetsAt, status}`, `overageStatus`, `isUsingOverage`.
- Claude Code has **no standalone usage query**. Fallback, as documented: cache the last event (every run refreshes it). When the cache is older than `claude_usage_max_age_minutes` at a switch decision, make one minimal probe (`haiku`, no tools, no session persistence; about 23k cached input tokens). The probe can be disabled with `claude_probe: false`. Interactive Claude sessions (like the one that wrote this) draw on the same quota and aren't seen until the next observation.
- The text of a usage-limit `result` was **not** observed live. Detection relies first on `rate_limit_event.status == "rejected"`, then on patterns.

### Existing open-source tools (searched, not adopted)

tasuki, hydra, LegCLI, ai-handoff, cdx-manager, ccswap and codex-switch were considered. They scrape terminal output or PTYs, require API keys, or switch accounts rather than tasks. All are a few months old. None uses the Codex App Server rate-limit API, and none provides Git, lock or task safety. Reused instead: the standard `CLAUDE.md` → `@AGENTS.md` import convention, and each CLI's native structured-output and resume features.

## 2. Architecture

```
handoff/cli.py           argparse commands
handoff/orchestrator.py  loop: next task -> select provider -> transfer -> run -> after_run bookkeeping
handoff/providers.py     CodexProvider / ClaudeProvider: build_cmd, handle_event, auth_check, read_usage; run() + classify()
handoff/usage.py         App Server client, rate_limit_event parser, Claude probe, simulated overrides
handoff/record.py        final-answer JSON schema, handoff record, prompt builder
handoff/tasks.py         .handoff/tasks.json queue
handoff/locks.py         named resource locks (O_EXCL files, park/transfer)
handoff/gitstate.py      read-only git snapshot; optional normal push with remote verification
handoff/store.py         atomic JSON writes, jsonl logs, flock
```

State (`<repo>/.handoff/`): `config.json` and `tasks.json` (may be committed), `handoff.json` (latest record, git-ignored), and `run/` (git-ignored: `state.json`, `events.jsonl`, `handoff-history.jsonl`, `logs/`, `locks/`, `orchestrator.lock`).

**Contract with providers.** The prompt contains the task, acceptance criteria, do-not-repeat list, `context_docs` paths, the latest handoff record, current Git state, commits since the provider's last turn, resources and an optional usage warning. Both CLIs enforce the same strict final JSON schema (`status`, `summary`, `completed_work`, `verified_findings`, `failed_approaches`, `tests`, `relevant_files`, `outstanding_issues`, `next_action`, `commits`). That JSON is the handoff record. When it is missing (crash, limit, interrupt), the orchestrator reconstructs a record from Git and logs and labels it `source: reconstructed` and unverified.

**Ownership.** A `flock` on `run/orchestrator.lock` means only one orchestrator, and so only one provider process, works on a repo at a time. Provider runs are sequential, in their own process group, and killed as a group only on timeout or interrupt. Resource locks are parked only after the owning process has exited.

**Outcome classification order:** forced (timeout/interrupted) → structured success → `rate_limit_event` rejected → regex on error events and stderr (`usage_limit`, `auth`, `session_missing`, `transient`) → `no_result` (exit 0) → `crash`. Usage-limit, transient, auth and operator interrupts don't count toward `max_task_attempts`.

**Git.** The orchestrator never stages, commits, resets or forces anything. Agents commit according to the repo's rules. It records HEAD, branch, ahead/behind, dirty paths (excluding `.handoff/`), the diff stat and commits made during each run, and it can optionally make a normal push.

## 3. Validation performed

- 43 automated tests (`python3 -m unittest -v`) using fake `codex` and `claude` executables that emit the real event shapes captured above. They cover: normal run; prepare threshold; preemptive switch with continuation; unexpected Codex exhaustion mid-task; Claude exhaustion; return with hysteresis; both providers unavailable (stop, and wait-until-reset with a fake clock); mid-run interrupt at threshold; uncommitted work marked unverified; failed and successful auto-push; missing auth; auth error during a run; crash until failed; transient retry; stale session fallback; resume with reconciliation of a human commit; game lock parked and visible to the next provider; detached experiment lock not parked; conflicting lock ownership; corrupted record and state; API-key source detection; dry run; manual override; single-orchestrator lock; dependencies and priority; parsers; classification; config validation; Codex resume command; git porcelain column parsing; CLI lock commands; operator terminals (open and wait, already ready, timeout without duplicate launch, refusal inside provider runs and with uncommitted config); tasks added by another process during a run.
- Live: `handoff doctor` against the real CLIs, and real `account/rateLimits/read` and `rate_limit_event` readings.
- Live end-to-end (throwaway repo, simulated thresholds, `routine` tier):
  1. Codex at a simulated 86% received the checkpoint instruction. It implemented and tested milestone 1, could not commit (sandbox finding above) and honestly reported `blocked` with a precise next action.
  2. After the sandbox fix, with Codex at a simulated 92%, the orchestrator switched to Claude (haiku). Claude committed Codex's milestone-1 files **byte-identically** (md5 verified) using Codex's suggested message, implemented only milestone 2, and committed it separately. 7/7 tests pass. That took 17 s and 8 tool calls.
  3. Return path (dry run): Codex 5h at 45% kept Claude. At 12% (weekly still 40%), the orchestrator returned to Codex.
- **Live T1 review run (24 December 2026, research tier, 215 s, about 1% of the 5h window):** Codex committed `04118f5` from inside its `workspace-write` sandbox. Because the orchestrator never commits, this confirms the `git_writable` override in a real run. The run's record also exposed a snapshot bug: stripping `git status --porcelain` output shifted the first line's columns, so a `.handoff/` path was listed and counted as staged. Fixed, with a test.
- **Not yet live-tested:** real usage-limit error texts from either provider; Codex session resume in a live run (tested with fakes only).

## 4. Known limitations

1. Switching happens only between runs. A long single run can overshoot `switch` and is stopped only at `interrupt` (98%) or by the provider's own limit error. Keep tasks bounded.
2. Claude usage is observed, not queried. An interactive Claude session consuming quota in parallel is not seen until the next observation or probe.
3. Usage-limit and auth error texts are partly inferred. Verify them the first time a real limit occurs (`result.json` → `matched`, `stderr_tail`) and adjust `error_patterns`.
4. The default `claude --permission-mode auto` may refuse some actions in headless mode. A refusal shows up as `blocked` or `no_result`. Choose args for each project deliberately; `bypassPermissions` is not the default for a reason.
5. Codex sessions resume only on the same machine and `CODEX_HOME`. Cross-provider context is the handoff record only, by design.
6. One repository per orchestrator process. There is no parallel multi-repo scheduling.
7. Resource-lock parking trusts that a provider's commands stop when its process exits. A tool the provider started outside its process group must use `--pid` locks.

### T1 review of installed codex-cli 0.180.0

- **Arguments.** With an empty Codex home and a deliberately absent schema file, both generated commands reached schema loading. This exercised stdin `-`, `--json`, `--output-schema`, model, effort, approval and sandbox settings without a model call. Resume rejected `-s`. The adapter converts split and equals forms of `-s` and `--sandbox` to `-c sandbox_mode=...` on resume. The CLI marks `-c` deprecated. Custom arguments must work on both commands. Live session restoration remains untested.
- **Schema.** The schema closes both objects with `additionalProperties: false` and requires every property, including all three test fields. The orchestrator now checks those constraints, types and enums locally before trusting a completion. The offline probe cannot establish which malformed schemas the service rejects.
- **Git writes.** Both commands accept the writable roots argument. The adapter emits UTF-8 directly because JSON surrogate pairs for non-BMP paths are invalid TOML escapes. A resume probe with an emoji path reached schema loading. The repeat sandbox probe stopped before running either write because the App Server socket directory failed the ownership/mode 0700 check. Section 1 records the earlier successful probe. The override assumes an ordinary checkout with a real `.git` directory and replaces the configured writable roots list. Linked worktrees use a file pointing to separate metadata. The override targets workspace-write and a live resumed commit remains unverified.
- **Exhaustion.** The installed binary contains “You've hit your usage limit”, “Your included usage is exhausted.” and workspace out-of-credits messages. The generated `v2/GetAccountRateLimitsResponse.json` confirms the parser's field names and workspace owner/member usage-limit and credits-depleted codes. The default patterns now cover those codes and the included-usage text. Fake turn failures exercise classification. Exact live wording and event placement remain unverified. Broad matches such as HTTP 429 can also indicate temporary throttling.

## 5. Recommended next features, by practical value

1. **Capture the real limit errors the first time they happen.** Freeze them as fixtures and tighten `error_patterns`. Cheap and high value.
2. ~~SMB4 integration~~ Done 24 December 2026: SMB4RTTS has `.handoff/config.json` (AGENTS.md model mapping, project docs as `context_docs`, `git.auto_push`, a `game` resource whose park hook is the read-only `scripts/game-state`), a CLAUDE.md with Claude model equivalents, and a provider-handoff section in AGENTS.md. Integration testing found and fixed two tool bugs: hook output clipped from the front (limit raised to 2000 characters) and `handoff lock status` crashing.
3. **Optional `account/rateLimits/updated` subscription** during long Codex runs, replacing polling. Only worth it if polling cost becomes visible.
4. **Per-task run budget** (`max_minutes`), so research tasks checkpoint before usage climbs.
5. **systemd user unit or cron wrapper** for `handoff run` after resets. Only if unattended overnight operation is wanted.

Not recommended: a dashboard, a database, or an AI coordinator. Everything above is reachable through `handoff status`, `metrics` and the log files.
