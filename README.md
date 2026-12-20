# cmdc: use Command Code CLI as a cheap, parallel subagent

An [Agent Skill](https://agentskills.io) that lets your main coding agent (Antigravity, Claude Code, Codex, Cursor, ...) hand bounded tasks to the [Command Code](https://commandcode.ai) CLI (`cmd`) running headless. The subagent's reasoning, file reads and tool calls run on Command Code's models and quota. While running, the wrapper streams one-line tool-call progress to `stderr`, and on completion returns **a clean plain-text summary per task** (designed for LLMs to read with minimal token overhead), while independent tasks run **in parallel**.

It also ships a **live "which model should I use?" mode**: it pulls the current Command Code Go-plan model list and Artificial Analysis data, then computes a cost vs. intelligence Pareto frontier for you. Nothing is hard-coded, so it stays correct while models and prices change every week.

## Features

- **Headless delegation** through `cmd -p --output-format json`, with a wrapper that streams live tool/MCP progress (`stderr`) and prints a clean LLM-friendly plain-text summary (`stdout`, or `--format json` if needed).
- **Parallel batches** (`batch --tasks tasks.json --concurrency N`) with per-task model, timeout and working directory.
- **Session continuation** via `--resume <session_id>` (safe for parallel runs, unlike `-c`).
- **Read-only mode** for search and analysis tasks.
- **Live Pareto model picker** (`go_models.py` + `pareto.py`): effective cost per task after your plan's credit leverage, against Artificial Analysis Intelligence Index (or a coding benchmark of your choice).
- **Explicit-trigger only**: the skill is written so the agent uses it only when you ask (`/cmdc`, "use cmd as a subagent", "I'm low on tokens").
- Python standard library only. No dependencies.

## Requirements

- Python 3.9+
- Command Code CLI: `npm i -g command-code`, then `cmd login` (check with `cmd status`)
- Network access for the shell commands the agent runs (see Notes)

## Install

With the [skills CLI](https://github.com/vercel-labs/skills):

```bash
npx skills add wyl2003/cmdc-skill
```

Or copy `skills/cmdc/` into your agent's skills directory:

| Agent | Directory |
| --- | --- |
| Antigravity | `~/.gemini/config/skills/` |
| Claude Code | `~/.claude/skills/` |
| Codex CLI | `~/.codex/skills/` |
| Generic / project-local | `.agents/skills/` |

```bash
git clone https://github.com/wyl2003/cmdc-skill
cp -r cmdc-skill/skills/cmdc ~/.claude/skills/
```

## Usage

Just tell your agent:

```text
/cmdc add unit tests for src/parser.py and type hints for src/lexer.py, in parallel
/cmdc use hy4-flash to summarize what the files in ./docs cover
/cmdc compare prices and pick me a model
```

Or call the scripts directly:

```bash
# one task
python3 skills/cmdc/scripts/cmd_agent.py run --cwd /abs/repo \
  --prompt "Add type hints to /abs/repo/src/lexer.py. Do not touch other files."

# read-only analysis with a specific model
python3 skills/cmdc/scripts/cmd_agent.py run --cwd /abs/repo --readonly -m kimi-k2.5 \
  --prompt "List every public function in /abs/repo/src and what it does."

# parallel batch
python3 skills/cmdc/scripts/cmd_agent.py batch --tasks tasks.json --concurrency 4

# follow up on an earlier session
python3 skills/cmdc/scripts/cmd_agent.py run --cwd /abs/repo --resume <session_id> \
  --prompt "Also handle the empty-input case."
```

Example output (live progress on `stderr` + concise plain-text report on `stdout`):

```text
[cmdc:prime] started (model: deepseek/deepseek-v4.1-flash)
[cmdc:prime] turn 1 -> read_directory (/abs/repo)
[cmdc:prime] turn 2 -> write_file (/abs/repo/is_prime.py)
[cmdc:prime] turn 3 -> shell_command (python3 is_prime.py)
[cmdc:prime] done in 9.9s

[prime] OK | model: deepseek/deepseek-v4.1-flash | 9.9s | session: 0b41dea4-...
Tools: read_directory x1, write_file x1, shell_command x1
Files touched: /abs/repo/is_prime.py
Tokens: 64,504 input (52,224 cached), 423 output
Log: /tmp/cmdc-logs/prime-99098.ndjson

Created `is_prime.py`; running it prints `True`.
```

In a real test, two independent tasks (9.9 s and 27.2 s on their own) finished in 28.0 s wall-clock when run as one batch.

### Pick a model: live Pareto frontier

```bash
python3 skills/cmdc/scripts/go_models.py --out rows.json
python3 skills/cmdc/scripts/pareto.py rows.json --drop-zero-cost \
  --columns tasks_per_month,pool_usd,cc_requests_per_month,note
```

Sample output (from 2026-12-15; yours will differ, which is the point):

```text
| ⭐ | model                  | intelligence | effective_cost | tasks_per_month |
| ⭐ | tencent/hy4-flash      | 24.3         | 0.00937        | 106.8           |
| ⭐ | meta/muse-ember-1.1    | 40.76        | 0.01288        | 77.6            |
| ⭐ | minimax/minimax-m4     | 46.7         | 0.28955        | 3.5             |
```

`effective_cost = list_cost_per_task / pool_usd`, where `list_cost_per_task` is Artificial Analysis's cost to run its Intelligence Index (scaled by the Command Code / AA per-token price ratio when they differ, with peak and off-peak priced separately) and `pool_usd` is the model's monthly credit pool on your plan ($6 means $1 buys $6 of usage). Models missing either number are listed under "insufficient data" instead of being guessed. Use `--maximize terminalbench_4_1_pct` to optimize for a coding-agent benchmark instead.

Limits to keep in mind: the Intelligence Index measures general capability, not your specific task; cost per task assumes AA's token usage; the plan's credit pools and free promotions change, so check `free_until` before betting on a free model. Scraping depends on the two sites' page layouts; if a layout changes the script fails loudly and the skill tells the agent to fall back to reading the pages by hand.

## Notes

- **Network**: `cmd` must reach the Command Code API. If your agent sandboxes shell commands without network, the run fails with exit code 6 ("Unable to connect to the API"). Allow network for these commands (in Antigravity, that is `BypassSandbox: true`).
- **Safety**: write tasks run with `--yolo` (no permission prompts). Only point `--cwd` at a project or scratch directory. For risky parallel edits in a git repo, use `cmd -w` worktrees, and never let two tasks write the same file.
- **Always verify** subagent output (tests, diff). Cheap models make mistakes.
- Logs of every run are written to `/tmp/cmdc-logs/` (override with `--log-dir`).

## Related projects

Several small projects also bridge agents to Command Code, for example [`Lehsqa/command-code-subagent`](https://github.com/Lehsqa/command-code-subagent) (shard-and-controller workflow for Codex/Claude Code), [`EvrenGP/commandcode-bridge`](https://github.com/EvrenGP/commandcode-bridge) (Claude Code plugin with routing and usage), [`RazAndAlex/vnext-workforce`](https://github.com/RazAndAlex/vnext-workforce) (multi-provider worker records) and [`multi-zhangyang/commandcodex`](https://github.com/multi-zhangyang/commandcodex) (Antigravity to Codex pairing). `cmdc` is deliberately small: one skill, three stdlib scripts, host-agnostic, plus the live price/intelligence frontier.

## License

MIT
