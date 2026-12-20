---
name: cmdc
description: "Delegate well-scoped sub-tasks (single-file edits, tests, type hints, refactors, code search) to the external Command Code CLI (`cmd`) running headless, singly or in parallel, instead of built-in subagents, to save the main model's tokens. Use ONLY when the user explicitly asks (e.g. /cmdc, 'use cmd as a subagent', 'I'm low on tokens'). Also use when the user asks to compare prices or pick a model for the Command Code Go plan: fetches live data and computes a cost-vs-intelligence Pareto frontier."
---

# cmdc: Command Code CLI as an external subagent

Hand bounded work to the [Command Code](https://commandcode.ai) CLI (`cmd`) in headless mode. The reasoning, file reads and tool calls happen on Command Code's models and quota. While running, the wrapper streams concise tool-call progress lines to stderr, and on completion prints a clean plain-text summary (no noisy JSON braces by default), so the main model spends far fewer tokens and independent tasks can run in parallel.

## When to use

- **Only on explicit request** (`/cmdc ...`, "use cmd as a subagent", "I'm low on tokens"). Never auto-trigger: when the user has plenty of budget, use the host agent's own subagents.
- **Good fits**: single-file implementation or edits, adding tests, type annotations, mechanical refactors, code search plus summary.
- **Keep for yourself**: planning, architecture decisions, cross-module integration, final review.
- Works in any agent that can run shell commands, in normal or orchestrator/plan mode.

## Prerequisites

`cmd` installed (`npm i -g command-code`) and logged in (`cmd login`; check with `cmd status`). Python 3.9+. No other dependencies.

## Calling it

`<skill_dir>` below is the directory containing this SKILL.md.

**Network access is required.** `cmd` talks to the Command Code API. If your agent sandboxes shell commands without network, a sandboxed run fails with exit code 6 ("Unable to connect to the API"). Run these commands with network access allowed (in Antigravity: `BypassSandbox: true`). Long jobs are best run in the background; wait for the completion notification instead of polling.

### Single task

```bash
python3 <skill_dir>/scripts/cmd_agent.py run \
  --cwd /abs/path/to/workdir \
  --prompt "<self-contained task>" \
  [--model <name>] [--readonly] [--max-turns 15] [--timeout 600]
```

For multi-line or complex prompts, prefer writing the prompt to a scratch file and passing `--prompt-file /abs/path/to/prompt.txt` instead of `--prompt "..."` so shell commands stay clean and prefix-matchable.

`--readonly` omits `--yolo`, for search/analysis tasks. Write tasks run with `--yolo` (no permission prompts), so only point `--cwd` at the user's project or a scratch directory, never `/` or `$HOME`.

### Parallel batch

Write a JSON list to a scratch file (`id`, `cwd`, `prompt` required; optional `model`, `readonly`, `max_turns`, `resume`, `timeout`):

```json
[
  {"id": "tests", "cwd": "/abs/repo", "prompt": "Add unit tests for /abs/repo/src/a.py ..."},
  {"id": "types", "cwd": "/abs/repo", "prompt": "Add type hints to /abs/repo/src/b.py ..."}
]
```

```bash
python3 <skill_dir>/scripts/cmd_agent.py batch --tasks /abs/tasks.json --concurrency 4
```

Or start several `run` commands as separate background jobs.

### Output & live progress

- **Live progress (`stderr`)**: streams one-line progress updates in real time as `cmd` executes (`started (model: ...)`, `turn N -> tool (target)`, `MCP server.action`, `done in ...s`). Pass `--quiet` to suppress.
- **Final report (`stdout`)**: concise plain-text summary by default — status, model, duration, `session` ID, tools used, files touched, token usage, full NDJSON `log` path (in `/tmp/cmdc-logs/`; open only when debugging), and the subagent's final summary. Batch mode prints overall counts + wall time followed by one section per task. Pass `--format json` if a script needs machine-readable JSON.

### Rules that matter

- **Prompts must be self-contained.** The subagent cannot see this conversation. Include absolute paths, the requirement, the acceptance check (for example the test command), and "do not modify other files".
- **Parallel tasks must not write the same files.** For risky parallel edits in a git repo, use `cmd -w` (isolated worktrees); the wrapper does not add it for you.
- **Follow-ups**: pass the earlier `session_id` as `--resume <id>`. Do not use `-c` in parallel runs (ambiguous).
- **Always verify the result yourself** (run the tests, read the diff). Cheap models make mistakes.

## Model selection

- **Default**: do not pass `--model`; `cmd` uses its own default (the user can change it with `cmd config` or `/model` inside `cmd`). Do not hard-code or push specific models: the lineup and prices change weekly.
- **User names a model** (e.g. "/cmdc use hy4-flash for the tests"): pass `--model <name>` (short names work) or set `"model"` per task in batch JSON. If it fails, run `cmd --list-models` and suggest the closest valid name; never substitute silently.
- **Listing models**: only when asked, with `cmd --list-models`.

## Price comparison / Pareto mode (only when asked)

Use when the user asks to compare prices, find the best value, or pick a model for their Command Code plan. Never answer from memory: pull live data.

1. **Fetch** (needs network):
   ```bash
   python3 <skill_dir>/scripts/go_models.py --out /abs/scratch/rows.json
   ```
   It reads the live Go plan page (models, per-token prices, per-model monthly credit pools, requests/month, free deals, peak/off-peak pricing) and the Artificial Analysis leaderboard (Intelligence Index, cost to run the index per task, Terminal-Bench/FrontierCode scores). Repeat `--alias "Command Code name=AA release name"` for models whose names differ between the sites. If the script fails because a page layout changed, fall back to `curl`/browsing the same two pages by hand and build the rows file yourself with the same fields.
2. **Formula** (state it in your answer): `effective_cost = list_cost_per_task / pool_usd`.
   - `list_cost_per_task` = Artificial Analysis cost to run the Intelligence Index, scaled by the Command Code / AA per-token price ratio when they differ (peak and off-peak get separate rows).
   - `pool_usd` = the model's monthly credits on the plan ($1 buys that much usage, so $6 means 6x).
3. **Frontier**:
   ```bash
   python3 <skill_dir>/scripts/pareto.py /abs/scratch/rows.json --drop-zero-cost \
     --columns tasks_per_month,pool_usd,cc_requests_per_month,note
   ```
   Add `--maximize terminalbench_4_1_pct` for a coding-agent-specific frontier. Drop `--drop-zero-cost` to include free promos; check `free_until` before recommending one.
4. **Present** a table: frontier models starred, effective cost, intelligence, estimated tasks per month, plus the sources and today's date. Rows with missing data go under "insufficient data": never guess numbers. Mention caveats: the Intelligence Index measures general capability rather than your task, and cost per task assumes AA's token usage.
5. Let the user choose. Do not change their `cmd` configuration.
6. *Optional, only if the user wants measured numbers*: run the same small task through `cmd_agent.py run --model X` for 2-4 frontier candidates and compare the returned `usage` and `duration_ms`.

## Alternative integration

For a long-lived two-way connection instead of one process per task, Command Code also speaks ACP over stdio: `cmd acp`.
