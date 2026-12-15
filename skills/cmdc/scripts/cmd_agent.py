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
import time
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_LOG_DIR = "/tmp/cmdc-logs"
DEFAULT_MAX_TURNS = 15
DEFAULT_TIMEOUT = 600
DEFAULT_CONCURRENCY = 4


def _sanitize_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    return cleaned or "task"


def _parse_ndjson(stdout: str) -> dict[str, Any]:
    tool_counts: Counter[str] = Counter()
    files_touched: list[str] = []
    seen_files: set[str] = set()
    model: str | None = None
    session_id: str | None = None
    last_result: dict[str, Any] | None = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        msg_type = obj.get("type")
        if msg_type == "event":
            ev = obj.get("event")
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type")
            if ev_type == "run_start" and not session_id:
                sid = ev.get("sessionId")
                if isinstance(sid, str) and sid:
                    session_id = sid
            elif ev_type == "model_request_start" and not model:
                m = ev.get("model")
                if isinstance(m, str) and m:
                    model = m
            elif ev_type == "tool_queued":
                tool_name = ev.get("toolName")
                if isinstance(tool_name, str) and tool_name:
                    tool_counts[tool_name] += 1
                    if tool_name in ("write_file", "edit_file"):
                        inp = ev.get("input")
                        if isinstance(inp, dict):
                            fp = inp.get("file_path")
                            if isinstance(fp, str) and fp and fp not in seen_files:
                                seen_files.add(fp)
                                files_touched.append(fp)
        elif msg_type == "result":
            last_result = obj

    return {
        "tool_counts": dict(tool_counts),
        "files_touched": files_touched,
        "model": model,
        "session_id": session_id,
        "result": last_result,
    }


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
) -> dict[str, Any]:
    """Execute one headless `cmd` run and return a compact summary dict."""
    ts = int(time.time() * 1000)
    prefix = _sanitize_name(task_id) if task_id else str(ts)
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

    started = time.monotonic()
    exit_code: int | None = None
    stdout = ""
    stderr = ""
    timeout_hit = False
    not_found = False
    os_error: str | None = None

    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        exit_code = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timeout_hit = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", "replace") if exc.stdout else "")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", "replace") if exc.stderr else "")
    except FileNotFoundError:
        not_found = True
    except OSError as exc:
        os_error = str(exc)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    _write_log(log_path, stdout, stderr)

    if not_found:
        return {
            "id": task_id,
            "ok": False,
            "exit_code": None,
            "session_id": None,
            "model": model,
            "final_text": "",
            "error": "cmd executable not found in PATH; verify Command Code CLI installation",
            "tools": {},
            "files_touched": [],
            "usage": None,
            "duration_ms": elapsed_ms,
            "log": str(log_path),
        }

    if os_error is not None:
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

    parsed = _parse_ndjson(stdout)
    res = parsed["result"] or {}
    session_id = res.get("sessionId") or parsed["session_id"]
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

    return {
        "id": task_id,
        "ok": ok,
        "exit_code": exit_code,
        "session_id": session_id,
        "model": parsed["model"] or model,
        "final_text": final_text,
        "error": error,
        "tools": parsed["tool_counts"],
        "files_touched": parsed["files_touched"],
        "usage": usage,
        "duration_ms": duration_ms,
        "log": str(log_path),
    }


def _cmd_run(args: argparse.Namespace) -> int:
    summary = run_task(
        task_id=args.id,
        cwd=args.cwd,
        prompt=args.prompt,
        model=args.model,
        max_turns=args.max_turns,
        readonly=args.readonly,
        resume=args.resume,
        timeout=args.timeout,
        log_dir=args.log_dir,
    )
    print(json.dumps(summary, ensure_ascii=False))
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
        res = run_task(
            task_id=tid,
            cwd=str(item["cwd"]),
            prompt=str(item["prompt"]),
            model=item.get("model"),
            max_turns=int(item.get("max_turns", DEFAULT_MAX_TURNS)),
            readonly=bool(item.get("readonly", False)),
            resume=item.get("resume"),
            timeout=int(item.get("timeout", DEFAULT_TIMEOUT)),
            log_dir=args.log_dir,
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
    return 0 if failed_count == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Command Code CLI (`cmd`) subagent wrapper")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="Run a single headless cmd task")
    p_run.add_argument("--id", default=None, help="Optional task identifier")
    p_run.add_argument("--cwd", required=True, help="Working directory for cmd")
    p_run.add_argument("--prompt", required=True, help="Self-contained task prompt")
    p_run.add_argument("--model", default=None, help="Model override passed to -m")
    p_run.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    p_run.add_argument("--readonly", action="store_true", help="Omit --yolo for read-only tasks")
    p_run.add_argument("--resume", default=None, help="Resume an earlier session ID")
    p_run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    p_run.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    p_run.set_defaults(func=_cmd_run)

    p_batch = sub.add_parser("batch", help="Run multiple cmd tasks concurrently")
    p_batch.add_argument("--tasks", required=True, help="Path to JSON list of task objects")
    p_batch.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    p_batch.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    p_batch.set_defaults(func=_cmd_batch)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
