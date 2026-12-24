# Steps when Codex's usage resets

Run these from a normal terminal. Each step says what to expect. Stop at any step that doesn't match and check the troubleshooting table in README.md.

## 1. Confirm Codex is available

```sh
cd ~/Projects/agent-handoff-orchestrator
git pull --ff-only
bin/handoff usage
```

Expect the `codex` line to show the `5h` window **below 90%**, ideally near 0% right after the reset. If it's still at or above 90%, wait: the line shows the time until the reset.

## 2. Check the installation (uses no quota)

```sh
python3 -m unittest -q      # expect: OK (33 tests)
bin/handoff doctor          # expect: "all required checks passed"
```

## 3. Preview the review run (runs nothing)

```sh
bin/handoff run --provider codex --task T1 --dry-run
```

Expect `would run codex on T1`, with model `{'model': None, 'effort': 'high'}` (your default Codex model at high effort), and the printed prompt.

## 4. Run the Codex review

```sh
bin/handoff run --provider codex --task T1
```

The task is the review of the Codex-specific parts (flags, schema, sandbox override, error texts), with fixes and tests. It stops by itself when T1 is completed, checkpointed, blocked or failed. Ctrl+C stops it gracefully; work stays in the working tree.

If Codex reports `checkpointed`, run the same command again. It resumes the same Codex session, which also tests live session resume.

## 5. Review what Codex did

```sh
bin/handoff status          # outcome and task status, plus the log folder of the run
bin/handoff record          # Codex's own report: findings, tests, next action
git log --oneline -5        # Codex's commits (it commits; it cannot push from its sandbox)
git status --short          # anything left uncommitted
python3 -m unittest -q
```

What to check:

- **Codex made a commit.** That confirms the `.git` sandbox fix works in a real run; it was the last unverified item. If it reported `blocked` because of "read-only" or "sandbox" instead, send me the run's `cmd.json` and `stdout.jsonl` from the log folder that `status` names.
- **Tests still pass.**
- **The findings make sense.** Each one should be either fixed with a test or listed under docs/DESIGN.md section 4.

## 6. Push the reviewed commits

```sh
git push origin main
```

## 7. Optional: return the workflow to automatic mode

Nothing is pinned. `--provider` applies to one invocation only. From now on `bin/handoff run` chooses the provider by usage. To check:

```sh
bin/handoff status          # "active provider: codex"; no override shown
```

## After that

- Ask Claude or Codex to integrate the tool into SMB4RTTS (docs/DESIGN.md section 5, item 2). Don't resume the player-lock investigation until that integration is in place and checked.
- If a real usage-limit error happens at any point, keep that run's log folder. It holds the first real sample needed to tighten the error matching (docs/DESIGN.md section 5, item 1).
