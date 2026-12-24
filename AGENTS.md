# agent-handoff-orchestrator

Deterministic tool that runs Codex CLI and Claude Code non-interactively against any Git repository and hands work between them when subscription usage limits approach. Read README.md (usage) and docs/DESIGN.md (architecture, verified provider interfaces, limitations) before changing code.

- Python 3 standard library only. No new dependencies, frameworks, databases or daemons without a demonstrated need.
- Package layout: `handoff/` (cli, orchestrator, providers, usage, record, tasks, locks, gitstate, store, config), `tests/` with fake provider CLIs in `tests/fakes/`.
- Run `python3 -m unittest -v` before every commit. Add a scenario test with the fake providers for each behaviour change. Never exhaust a real subscription for testing; use usage overrides.
- Provider event formats must match what the installed CLIs emit. When a CLI changes, capture a real sample, update the parser and the fake together, and record the CLI version in docs/DESIGN.md.
- Safety invariants: never enable paid API usage or overage, never consume Codex rate-limit reset credits, never read credentials or call private endpoints, never force-push or rewrite history, never discard working-tree changes.
- Commit focused, verified changes with descriptive messages. The remote is origin/main (GitHub). The Codex sandbox has no network, so a human pushes after review.
