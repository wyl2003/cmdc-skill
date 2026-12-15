#!/usr/bin/env python3
"""Compute a cost-intelligence Pareto frontier from a JSON list of model rows."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any


def _is_valid_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _format_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        if value == 0:
            return "0"
        return f"{value:.6g}"
    return str(value).replace("|", "\\|").replace("\n", " ")


def compute_pareto(
    rows: list[dict[str, Any]],
    *,
    maximize: str = "intelligence",
    minimize: str = "effective_cost",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Return (sorted_valid_rows_with_frontier_flag, insufficient_rows, extra_keys)."""
    valid: list[dict[str, Any]] = []
    insufficient: list[dict[str, Any]] = []
    extra_keys: list[str] = []
    seen_extra: set[str] = set()
    reserved = {"model", maximize, minimize}

    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in row:
            if key not in reserved and key not in seen_extra:
                seen_extra.add(key)
                extra_keys.append(key)

        max_val = row.get(maximize)
        min_val = row.get(minimize)
        if _is_valid_number(max_val) and _is_valid_number(min_val):
            entry = dict(row)
            entry["_max"] = float(max_val)
            entry["_min"] = float(min_val)
            valid.append(entry)
        else:
            insufficient.append(row)

    for i, row_a in enumerate(valid):
        dominated = False
        for j, row_b in enumerate(valid):
            if i == j:
                continue
            if (
                row_b["_max"] >= row_a["_max"]
                and row_b["_min"] <= row_a["_min"]
                and (row_b["_max"] > row_a["_max"] or row_b["_min"] < row_a["_min"])
            ):
                dominated = True
                break
        row_a["_frontier"] = not dominated

    valid.sort(key=lambda r: (r["_min"], -r["_max"], str(r.get("model", ""))))
    return valid, insufficient, extra_keys


def format_markdown(
    valid: list[dict[str, Any]],
    insufficient: list[dict[str, Any]],
    extra_keys: list[str],
    *,
    maximize: str,
    minimize: str,
) -> str:
    """Format valid rows as a markdown table plus an insufficient-data section."""
    headers = ["⭐", "model", maximize, minimize, *extra_keys]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]

    for row in valid:
        star = "⭐" if row.get("_frontier") else ""
        cells = [
            star,
            _format_cell(row.get("model", "")),
            _format_cell(row.get(maximize)),
            _format_cell(row.get(minimize)),
            *[_format_cell(row.get(k)) for k in extra_keys],
        ]
        lines.append("| " + " | ".join(cells) + " |")

    if insufficient:
        lines.append("")
        lines.append("### Insufficient Data")
        for row in insufficient:
            model_name = row.get("model", "<unknown>")
            missing = [k for k in (maximize, minimize) if not _is_valid_number(row.get(k))]
            lines.append(f"- `{model_name}`: missing/non-numeric {', '.join(missing)}")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compute cost-intelligence Pareto frontier")
    parser.add_argument("rows_json", help="Path to JSON file containing a list of model rows")
    parser.add_argument("--maximize", default="intelligence", help="Metric key to maximize")
    parser.add_argument("--minimize", default="effective_cost", help="Metric key to minimize")
    parser.add_argument("--drop-zero-cost", action="store_true", help="Ignore free (zero-cost) rows, e.g. promos that are about to expire")
    parser.add_argument("--columns", default=None, help="Comma-separated extra columns to show (default: all)")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    raw = json.loads(Path(args.rows_json).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("Input JSON must be a list of objects")

    if args.drop_zero_cost:
        raw = [r for r in raw if r.get(args.minimize) != 0]
    valid, insufficient, extra_keys = compute_pareto(
        raw,
        maximize=args.maximize,
        minimize=args.minimize,
    )
    if args.columns:
        wanted = [c.strip() for c in args.columns.split(",") if c.strip()]
        extra_keys = [k for k in wanted if k in extra_keys]
    print(
        format_markdown(
            valid,
            insufficient,
            extra_keys,
            maximize=args.maximize,
            minimize=args.minimize,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
