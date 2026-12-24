"""Summarize result files: python -m bench.report bench/results/FILE.jsonl ..."""

import json
import sys
from itertools import groupby
from pathlib import Path

import numpy as np


def load(paths: list[Path]) -> list[dict]:
    return [json.loads(line) for p in paths for line in Path(p).read_text().splitlines()]


def percentile(values: list[float], q: float) -> float | None:
    return float(np.percentile(values, q)) if values else None


def summarize(rows: list[dict]) -> list[dict]:
    """One line per task and variant. Every trial counts, including failed ones."""

    def key(r: dict) -> tuple:
        return r["task"], r["variant"], r["model"]

    out = []
    for (task, variant, model), group in groupby(sorted(rows, key=key), key):
        g = list(group)
        acted = [r["first_action_ms"] for r in g if r["first_action_ms"] is not None]
        finished = [r["complete_ms"] for r in g if r["complete_ms"] is not None]
        guesses = [r["guess"] for r in g if r["guess"]]
        out.append(
            {
                "task": task, "variant": variant, "model": model, "n": len(g),
                "success": sum(r["ok"] for r in g) / len(g),
                "wrong": sum(r["wrong"] for r in g),
                "no_action": len(g) - len(acted),
                "first_p50": percentile(acted, 50), "first_p95": percentile(acted, 95),
                "complete_p50": percentile(finished, 50), "complete_p95": percentile(finished, 95),
                "guess_hits": f"{guesses.count('hit')}/{len(guesses)}" if guesses else "–",
                "requests": sum(r["requests"] for r in g) / len(g),
                "cost_per_1000": 1000 * sum(r["cost_usd"] for r in g) / len(g),
            }
        )  # fmt: skip
    return out


def table(summary: list[dict]) -> str:
    def ms(v: float | None) -> str:
        return "–" if v is None else f"{v:.0f}"

    lines = [
        "| Task | Variant | n | Success | First action p50 (ms) | p95 | Complete p50 (ms) | p95 "
        "| Wrong actions | No action | Guess hits | Requests | USD per 1,000 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in summary:
        lines.append(
            f"| {s['task']} | {s['variant']} | {s['n']} | {s['success']:.0%} | {ms(s['first_p50'])} "
            f"| {ms(s['first_p95'])} | {ms(s['complete_p50'])} | {ms(s['complete_p95'])} | {s['wrong']} "
            f"| {s['no_action']} | {s['guess_hits']} | {s['requests']:.1f} | {s['cost_per_1000']:.2f} |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    print(table(summarize(load([Path(p) for p in sys.argv[1:]]))))
