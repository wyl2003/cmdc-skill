#!/usr/bin/env python3
"""Headless wrapper for invoking Command Code CLI (`cmd`) as an external subagent."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_LOG_DIR = "/tmp/cmdc-logs"
DEFAULT_MAX_TURNS = 15
DEFAULT_TIMEOUT = 600
DEFAULT_CONCURRENCY = 4

_STDERR_LOCK = threading.Lock()


def _emit_progress(tag: str, message: str, *, quiet: bool = False) -> None:
    if quiet:
        return
    with _STDERR_LOCK:
        sys.stderr.write(f"[cmdc:{tag}] {message}\n")
        sys.stderr.flush()


def _sanitize_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    return cleaned or "task"


def _format_tool_name(tool_name: str) -> str:
    if tool_name.startswith("mcp__"):
        parts = tool_name[5:].split("__", 1)
        if len(parts) == 2:
            return f"MCP {parts[0]}.{parts[1]}"
        return f"MCP {tool_name[5:]}"
    if "__" in tool_name:
        parts = tool_name.split("__", 1)
        return f"MCP {parts[0]}.{parts[1]}"
    return tool_name


def _compact(text: str, limit: int = 80) -> str:
    s = re.sub(r"\s+", " ", text.strip())
    return s[: limit - 3] + "..." if len(s) > limit else s


def _summarize_tool_input(inp: Any) -> str:
    if not isinstance(inp, dict) or not inp:
        return ""
    if "ServerName" in inp and "ToolName" in inp:
        return f"{inp['ServerName']}.{inp['ToolName']}"
    preferred_keys = (
        "file_path",
        "path",
        "paths",
        "files",
        "command",
        "url",
        "pattern",
        "query",
        "action",
        "name",
        "description",
    )
    for key in preferred_keys:
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return _compact(val)
        if isinstance(val, list) and val:
            items = [Path(str(x)).name if "/" in str(x) else str(x) for x in val[:4]]
            suffix = f", +{len(val) - 4}" if len(val) > 4 else ""
            return _compact(", ".join(items) + suffix)
    for val in inp.values():
        if isinstance(val, str) and val.strip():
            return _compact(val)
    return ""


def _parse_ndjson_line(
    raw_line: str,
    state: dict[str, Any],
    *,
    tag: str,
    quiet: bool,
) -> None:
    line = raw_line.strip()
    if not line.startswith("{"):
        return
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(obj, dict):
        return

    msg_type = obj.get("type")
    if msg_type == "event":
        ev = obj.get("event")
        if not isinstance(ev, dict):
            return
        ev_type = ev.get("type")
        if ev_type == "run_start" and not state["session_id"]:
            sid = ev.get("sessionId")
            if isinstance(sid, str) and sid:
                state["session_id"] = sid
        elif ev_type == "turn_start":
            tn = ev.get("turnNumber")
            if isinstance(tn, int):
                state["turn"] = tn
        elif ev_type == "model_request_start":
            m = ev.get("model")
            if isinstance(m, str) and m and not state["model"]:
                state["model"] = m
                _emit_progress(tag, f"started (model: {m})", quiet=quiet)
        elif ev_type == "api_retry":
            attempt = ev.get("attempt")
            err = ev.get("error") or "retrying"
            _emit_progress(tag, f"api retry #{attempt}: {err}", quiet=quiet)
        elif ev_type == "tool_queued":
            tool_name = ev.get("toolName")
            if isinstance(tool_name, str) and tool_name:
                state["tool_counts"][tool_name] += 1
                inp = ev.get("input")
                if tool_name in ("write_file", "edit_file") and isinstance(inp, dict):
                    fp = inp.get("file_path")
                    if isinstance(fp, str) and fp and fp not in state["seen_files"]:
                        state["seen_files"].add(fp)
                        state["files_touched"].append(fp)
                label = _format_tool_name(tool_name)
                hint = _summarize_tool_input(inp)
                turn_str = f"turn {state['turn']} -> " if state["turn"] else ""
                detail = f" ({hint})" if hint else ""
                _emit_progress(tag, f"{turn_str}{label}{detail}", quiet=quiet)
        elif ev_type == "run_error":
            err = ev.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("name") or "run_error"
                _emit_progress(tag, f"error: {msg}", quiet=quiet)
    elif msg_type == "result":
        state["result"] = obj


def _build_argv(
    prompt: str,
    max_turns: int,
    readonly: bool,
    model: str | None,
    resume: str | None,
) -> list[str]:
    argv = [
        "cmd",
        "-p",
        prompt,
        "--output-format",
        "json",
        "--skip-onboarding",
        "--trust",
        "--no-auto-update",
        "--max-turns",
        str(max_turns),
    ]
    if not readonly:
        argv.append("--yolo")
    if model:
        argv.extend(["-m", model])
    if resume:
        argv.extend(["--resume", resume])
    return argv


def _write_log(log_path: Path, stdout: str, stderr: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    parts: list[str] = []
    if stdout:
        parts.append(stdout)
        if not stdout.endswith("\n"):
            parts.append("\n")
    if stderr:
        parts.append("--- STDERR ---\n")
        parts.append(stderr)
        if not stderr.endswith("\n"):
            parts.append("\n")
    log_path.write_text("".join(parts), encoding="utf-8")


def run_task(
    *,
    task_id: str | None,
    cwd: str,
    prompt: str,
    model: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    readonly: bool = False,
    resume: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    log_dir: str = DEFAULT_LOG_DIR,
    quiet: bool = False,
) -> dict[str, Any]:
    """Execute one headless `cmd` run, stream progress to stderr, and return summary."""
    ts = int(time.time() * 1000)
    prefix = _sanitize_name(task_id) if task_id else str(ts)
    tag = task_id or "run"
    log_path = Path(log_dir) / f"{prefix}-{os.getpid()}.ndjson"
    if log_path.exists():
        log_path = Path(log_dir) / f"{prefix}-{ts}-{os.getpid()}.ndjson"

    argv = _build_argv(
        prompt=prompt,
        max_turns=max_turns,
        readonly=readonly,
        model=model,
        resume=resume,
    )

    state: dict[str, Any] = {
        "tool_counts": Counter(),
        "files_touched": [],
        "seen_files": set(),
        "model": None,
        "session_id": None,
        "turn": 0,
        "result": None,
    }

    started = time.monotonic()
    exit_code: int | None = None
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    timeout_hit = False
    not_found = False
    os_error: str | None = None

    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

        def _read_stdout() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                stdout_lines.append(line)
                _parse_ndjson_line(line, state, tag=tag, quiet=quiet)

        def _read_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                stderr_lines.append(line)

        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_out.start()
        t_err.start()

        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timeout_hit = True
            proc.kill()
            exit_code = proc.wait()

        t_out.join(timeout=5)
        t_err.join(timeout=5)
    except FileNotFoundError:
        not_found = True
    except OSError as exc:
        os_error = str(exc)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    stdout = "".join(stdout_lines)
    stderr = "".join(stderr_lines)
    _write_log(log_path, stdout, stderr)

    if not_found:
        err_msg = "cmd executable not found in PATH; verify Command Code CLI installation"
        _emit_progress(tag, f"failed ({err_msg})", quiet=quiet)
        return {
            "id": task_id,
            "ok": False,
            "exit_code": None,
            "session_id": None,
            "model": model,
            "final_text": "",
            "error": err_msg,
            "tools": {},
            "files_touched": [],
            "usage": None,
            "duration_ms": elapsed_ms,
            "log": str(log_path),
        }

    if os_error is not None:
        _emit_progress(tag, f"failed ({os_error})", quiet=quiet)
        return {
            "id": task_id,
            "ok": False,
            "exit_code": None,
            "session_id": None,
            "model": model,
            "final_text": "",
            "error": os_error,
            "tools": {},
            "files_touched": [],
            "usage": None,
            "duration_ms": elapsed_ms,
            "log": str(log_path),
        }

    res = state["result"] or {}
    session_id = res.get("sessionId") or state["session_id"]
    final_text = res.get("finalText") or ""
    usage = res.get("usage")
    duration_ms = res.get("durationMs") if isinstance(res.get("durationMs"), int) else elapsed_ms

    if timeout_hit:
        error: str | None = "timeout"
        ok = False
    else:
        subtype = res.get("subtype")
        ok = exit_code == 0 and subtype == "success"
        if ok:
            error = None
        else:
            error = res.get("error") or (stderr.strip() or f"cmd failed (exit_code={exit_code}, subtype={subtype})")

    status_word = "done" if ok else f"failed (exit {exit_code})"
    _emit_progress(tag, f"{status_word} in {duration_ms / 1000:.1f}s", quiet=quiet)

    return {
        "id": task_id,
        "ok": ok,
        "exit_code": exit_code,
        "session_id": session_id,
        "model": state["model"] or model,
        "final_text": final_text,
        "error": error,
        "tools": dict(state["tool_counts"]),
        "files_touched": state["files_touched"],
        "usage": usage,
        "duration_ms": duration_ms,
        "log": str(log_path),
    }


def _format_usage(usage: dict[str, Any] | None) -> str | None:
    if not isinstance(usage, dict):
        return None
    inp = usage.get("inputTokens")
    out = usage.get("outputTokens")
    cache_read = usage.get("cacheReadTokens")
    parts: list[str] = []
    if isinstance(inp, int):
        cache_note = f" ({cache_read:,} cached)" if isinstance(cache_read, int) and cache_read > 0 else ""
        parts.append(f"{inp:,} input{cache_note}")
    if isinstance(out, int):
        parts.append(f"{out:,} output")
    return ", ".join(parts) if parts else None


def format_task_text(summary: dict[str, Any], *, heading: bool = False) -> str:
    """Format a task summary as concise, natural-language-friendly plain text."""
    status = "OK" if summary["ok"] else f"FAILED (exit {summary.get('exit_code')})"
    dur_s = (summary.get("duration_ms") or 0) / 1000.0
    model = summary.get("model") or "default"
    sid = summary.get("session_id") or "-"
    prefix = f"[{summary['id']}] " if heading and summary.get("id") else ""

    lines = [f"{prefix}{status} | model: {model} | {dur_s:.1f}s | session: {sid}"]

    tools = summary.get("tools") or {}
    if tools:
        tool_str = ", ".join(f"{_format_tool_name(k)} x{v}" for k, v in tools.items())
        lines.append(f"Tools: {tool_str}")

    files = summary.get("files_touched") or []
    if files:
        lines.append("Files touched: " + ", ".join(files))

    usage_str = _format_usage(summary.get("usage"))
    if usage_str:
        lines.append(f"Tokens: {usage_str}")

    lines.append(f"Log: {summary.get('log')}")

    if summary.get("error"):
        lines.append(f"Error: {summary['error']}")

    final_text = (summary.get("final_text") or "").strip()
    if final_text:
        lines.append("")
        lines.append(final_text)

    return "\n".join(lines)


def _resolve_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt is not None:
        return prompt
    raise ValueError("Provide either --prompt or --prompt-file")


def _cmd_run(args: argparse.Namespace) -> int:
    prompt = _resolve_prompt(args.prompt, args.prompt_file)
    summary = run_task(
        task_id=args.id,
        cwd=args.cwd,
        prompt=prompt,
        model=args.model,
        max_turns=args.max_turns,
        readonly=args.readonly,
        resume=args.resume,
        timeout=args.timeout,
        log_dir=args.log_dir,
        quiet=args.quiet,
    )
    if args.format == "json":
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(format_task_text(summary, heading=bool(args.id)))
    return 0 if summary["ok"] else 1


def _cmd_batch(args: argparse.Namespace) -> int:
    tasks_path = Path(args.tasks)
    raw = json.loads(tasks_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("--tasks JSON must be a list of task objects")

    wall_start = time.monotonic()
    results: list[dict[str, Any] | None] = [None] * len(raw)

    def _worker(idx: int, item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        tid = str(item.get("id") or f"task-{idx + 1}")
        prompt = _resolve_prompt(item.get("prompt"), item.get("prompt_file"))
        res = run_task(
            task_id=tid,
            cwd=str(item["cwd"]),
            prompt=prompt,
            model=item.get("model"),
            max_turns=int(item.get("max_turns", DEFAULT_MAX_TURNS)),
            readonly=bool(item.get("readonly", False)),
            resume=item.get("resume"),
            timeout=int(item.get("timeout", DEFAULT_TIMEOUT)),
            log_dir=args.log_dir,
            quiet=args.quiet,
        )
        return idx, res

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(_worker, i, t) for i, t in enumerate(raw)]
        for fut in concurrent.futures.as_completed(futures):
            idx, res = fut.result()
            results[idx] = res

    wall_ms = int((time.monotonic() - wall_start) * 1000)
    final_results = [r for r in results if r is not None]
    ok_count = sum(1 for r in final_results if r["ok"])
    failed_count = len(final_results) - ok_count

    if args.format == "json":
        print(json.dumps(final_results, ensure_ascii=False))
        print(
            json.dumps(
                {
                    "total": len(final_results),
                    "ok": ok_count,
                    "failed": failed_count,
                    "wall_ms": wall_ms,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(
            f"Batch finished: {ok_count}/{len(final_results)} succeeded, "
            f"{failed_count} failed (wall time: {wall_ms / 1000:.1f}s)"
        )
        for res in final_results:
            print("")
            print(format_task_text(res, heading=True))

    return 0 if failed_count == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Command Code CLI (`cmd`) subagent wrapper")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="Run a single headless cmd task")
    p_run.add_argument("--id", default=None, help="Optional task identifier")
    p_run.add_argument("--cwd", required=True, help="Working directory for cmd")
    prompt_grp = p_run.add_mutually_exclusive_group(required=True)
    prompt_grp.add_argument("--prompt", default=None, help="Self-contained task prompt")
    prompt_grp.add_argument("--prompt-file", default=None, help="Read task prompt from a UTF-8 text file")
    p_run.add_argument("--model", default=None, help="Model override passed to -m")
    p_run.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    p_run.add_argument("--readonly", action="store_true", help="Omit --yolo for read-only tasks")
    p_run.add_argument("--resume", default=None, help="Resume an earlier session ID")
    p_run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    p_run.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    p_run.add_argument("--format", choices=("text", "json"), default="text", help="Output format (default: text)")
    p_run.add_argument("--quiet", action="store_true", help="Suppress live progress lines on stderr")
    p_run.set_defaults(func=_cmd_run)

    p_batch = sub.add_parser("batch", help="Run multiple cmd tasks concurrently")
    p_batch.add_argument("--tasks", required=True, help="Path to JSON list of task objects")
    p_batch.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    p_batch.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    p_batch.add_argument("--format", choices=("text", "json"), default="text", help="Output format (default: text)")
    p_batch.add_argument("--quiet", action="store_true", help="Suppress live progress lines on stderr")
    p_batch.set_defaults(func=_cmd_batch)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
