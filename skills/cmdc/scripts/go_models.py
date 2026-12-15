#!/usr/bin/env python3
"""Build model rows for pareto.py from live public data (stdlib only).

Sources (fetched at run time, nothing is cached or hard-coded):
  * Command Code Go plan page  - models, per-token prices, monthly credit pools,
    estimated requests/month, free deals, peak/off-peak pricing.
  * Artificial Analysis leaderboard - Intelligence Index, cost to run the index
    per task, and a few coding benchmark scores.

effective_cost = list_cost_per_task / pool_usd
  list_cost_per_task : Artificial Analysis "cost to run the Intelligence Index"
                       (scaled by the Command Code / AA price ratio when the two
                       list different per-token prices).
  pool_usd           : the model's monthly credits on the plan ($1 buys that much
                       usage, e.g. $6 -> 6x leverage).

Usage:
  python3 go_models.py --out rows.json [--alias "Ergo 1.0=Amazon Ergo"]
  python3 pareto.py rows.json
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.request
from datetime import date
from typing import Any

GO_URL = "https://commandcode.ai/docs/plans/go"
AA_URL = "https://artificialanalysis.ai/leaderboards/models"
DEFAULT_POOL_USD = 6.0  # the plan's documented "standard credits" for new models


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (cmdc-skill)"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def rsc_text(page: str) -> str:
    """Concatenate Next.js flight-data chunks embedded in a page."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, flags=re.S)
    out: list[str] = []
    for chunk in chunks:
        try:
            out.append(json.loads('"' + chunk + '"'))
        except json.JSONDecodeError:
            continue
    return "".join(out)


def largest_array(text: str, start_regex: str) -> list[dict[str, Any]]:
    """Decode every JSON array that starts at a regex match; return the longest."""
    decoder = json.JSONDecoder()
    best: list[dict[str, Any]] = []
    for match in re.finditer(start_regex, text):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, list) and len(obj) > len(best):
            best = obj
    return best


def html_tables(page: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    for table in re.findall(r"<table[^>]*>(.*?)</table>", page, flags=re.S):
        rows: list[list[str]] = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table, flags=re.S):
            cells = [
                html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell))).strip()
                for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, flags=re.S)
            ]
            if cells:
                rows.append(cells)
        tables.append(rows)
    return tables


def money(text: str) -> float | None:
    m = re.search(r"\$?\s*([0-9][0-9,]*\.?[0-9]*)", text)
    return float(m.group(1).replace(",", "")) if m else None


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def clean_name(name: str) -> str:
    return re.sub(r"\s*\((latest|exp)\)", "", name, flags=re.I).strip()


def num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def find_aa_candidates(name: str, aliases: dict[str, str], by_release: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    target = norm(aliases.get(name, clean_name(name)))
    if target in by_release:
        return by_release[target]
    for release, items in by_release.items():  # e.g. "deepseekv41flash" -> "...1017" (date-like suffix)
        rest = release[len(target):]
        if release.startswith(target) and rest.isdigit() and len(rest) >= 4:
            return items
    return []


def pick_variant(cands: list[dict[str, Any]], cc_index: float | None) -> dict[str, Any] | None:
    valid = [c for c in cands if num(c.get("intelligenceIndex")) is not None and num(c.get("intelligenceIndexCostPerTask")) is not None]
    if not valid:
        return None
    if cc_index is not None:  # the variant Command Code itself reports
        return min(valid, key=lambda c: abs(c["intelligenceIndex"] - cc_index))
    return max(valid, key=lambda c: c["intelligenceIndex"])


def scaled_list_cost(aa: dict[str, Any], cc_in: float, cc_out: float) -> tuple[float | None, float | None]:
    ai, ao = num(aa.get("price1mInputTokens")), num(aa.get("price1mOutputTokens"))
    if not ai or not ao:
        return None, None
    ri, ro = cc_in / ai, cc_out / ao
    if abs(ri - ro) <= 0.02 * max(ri, ro, 1e-9):  # one uniform price ratio
        ratio = (ri + ro) / 2
        return float(aa["intelligenceIndexCostPerTask"]) * ratio, ratio
    return None, None  # input/output prices differ non-uniformly: unknown token split


def pct(scores: dict[str, Any], key: str) -> float | None:
    value = num(scores.get(key))
    return round(value * 100, 1) if value is not None else None


def build_rows(aliases: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    go_page = fetch(GO_URL)
    aa_page = fetch(AA_URL)

    cc_models = [m for m in largest_array(rsc_text(go_page), r'\[\{"slug":"') if m.get("minPlanName") == "Go"]
    aa_models = largest_array(rsc_text(aa_page), r'\[\{"id":"[0-9a-f-]{36}","release":')
    if not cc_models or not aa_models:
        raise RuntimeError(f"page layout changed: command_code_models={len(cc_models)} aa_models={len(aa_models)}")

    pools: dict[str, float] = {}
    requests_per_month: dict[str, int] = {}
    for table in html_tables(go_page):
        header = [h.lower() for h in table[0]] if table else []
        if "monthly credits" in header:
            for row in table[1:]:
                value = money(row[-1])
                if value is not None:
                    pools[row[0]] = value
        elif "requests / month" in header:
            for row in table[1:]:
                value = money(row[3])
                if value is not None:
                    requests_per_month[row[0]] = int(value)

    by_release: dict[str, list[dict[str, Any]]] = {}
    for item in aa_models:
        by_release.setdefault(norm(item["release"]["name"]), []).append(item)

    today = date.today().isoformat()
    rows: list[dict[str, Any]] = []
    for m in cc_models:
        name = m["name"]
        cc_index = num(m.get("intelligenceIndex"))
        pool = pools.get(name)
        pool_note = ""
        if pool is None:
            pool, pool_note = DEFAULT_POOL_USD, "pool assumed standard"
        aa = pick_variant(find_aa_candidates(name, aliases, by_release), cc_index)
        scores = (aa or {}).get("scores") or {}

        variants: list[tuple[str, float, float]] = [("", float(m.get("inputCost") or 0), float(m.get("outputCost") or 0))]
        tod = m.get("timeOfDay")
        if isinstance(tod, dict) and isinstance(tod.get("offPeak"), dict) and isinstance(tod.get("peak"), dict):
            variants = [
                ("off-peak", float(tod["offPeak"]["input"]), float(tod["offPeak"]["output"])),
                ("peak", float(tod["peak"]["input"]), float(tod["peak"]["output"])),
            ]

        deal = m.get("deal") if isinstance(m.get("deal"), dict) else {}
        for label, cc_in, cc_out in variants:
            row: dict[str, Any] = {
                "model": m["id"] + (f" ({label})" if label else ""),
                "name": name,
                "intelligence": round(aa["intelligenceIndex"], 2) if aa else cc_index,
                "terminalbench_4_1_pct": pct(scores, "terminalbench-4-1"),
                "frontiercode_2_pct": pct(scores, "frontiercode-2-0"),
                "list_cost": None,
                "pool_usd": pool,
                "effective_cost": None,
                "tasks_per_month": None,
                "cc_requests_per_month": requests_per_month.get(name),
                "aa_variant": aa["name"] if aa else None,
                "note": "; ".join(x for x in [pool_note, deal.get("note", "") if deal.get("free") else ""] if x),
                "free_until": deal.get("expires") if deal.get("free") else None,
                "date": today,
            }
            if cc_in == 0 and cc_out == 0:
                row.update(list_cost=0.0, effective_cost=0.0)
            elif aa:
                cost, ratio = scaled_list_cost(aa, cc_in, cc_out)
                if cost is not None:
                    row["list_cost"] = round(cost, 4)
                    row["effective_cost"] = round(cost / pool, 5)
                    row["tasks_per_month"] = round(pool / cost, 1)
                    if abs(ratio - 1) > 0.02:
                        row["note"] = "; ".join(x for x in [row["note"], f"AA cost scaled x{ratio:.2f} to Command Code prices"] if x)
                else:
                    row["note"] = "; ".join(x for x in [row["note"], "Command Code/AA price ratio not uniform; cost unknown"] if x)
            rows.append(row)

    meta = {"go_models": len(cc_models), "aa_models": len(aa_models), "date": today, "sources": [GO_URL, AA_URL]}
    return rows, meta


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch live Go-plan + Artificial Analysis data for pareto.py")
    parser.add_argument("--out", required=True, help="Where to write the JSON rows")
    parser.add_argument("--alias", action="append", default=[], metavar='"Command Code name=AA release name"',
                        help="Manual name mapping, repeatable (e.g. 'Ergo 1.0=Amazon Ergo')")
    args = parser.parse_args()

    aliases: dict[str, str] = {}
    for item in args.alias:
        if "=" not in item:
            parser.error(f"--alias needs 'A=B', got: {item}")
        left, right = item.split("=", 1)
        aliases[left.strip()] = right.strip()

    rows, meta = build_rows(aliases)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2)
    matched = sum(1 for r in rows if r["effective_cost"] is not None and r["intelligence"] is not None)
    print(json.dumps({**meta, "rows": len(rows), "complete_rows": matched, "out": args.out}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
