"""Run the benchmark: python -m bench.run --n 20

Trials run in blocks. A block is one task and one seed, tried by every variant in
random order, so slow spells at the API hit all variants alike.
"""

import argparse
import asyncio
import json
import random
import secrets
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from slipstream.agent import Agent
from slipstream.baseline import run_baseline
from slipstream.client import make_client
from slipstream.commands import ParseError
from slipstream.config import Config
from slipstream.execute import CommandFailed
from slipstream.metrics import Trace
from slipstream.model import BudgetExceeded, StreamInterrupted
from slipstream.state import Frame, LatestSlot

from .chrome import Chrome, Page
from .tasks import RELEASE_S, TASKS, Task, judge, shift_delay, timeline

BASELINES = {"baseline": False, "baseline_batched": True}
VARIANTS: dict[str, dict] = {
    "full": {},
    "guess_after_pause": {"guess_after_s": 0.25},
    "no_ws": {"ws": False},
    "no_warm": {"warm": False},
    "no_speculate": {"speculate": False},
    "no_stream_exec": {"stream_exec": False},
    "no_validate": {"validate": False},
}
TIMEOUT_S = 15
QUOTA_WAIT_S = 45
MAX_REFUSED = 20
RESULTS = Path(__file__).parent / "results"


def order_of_runs(tasks: list[str], variants: list[str], n: int) -> list[tuple[str, str, int]]:
    rng = random.Random(0)
    runs = []
    for seed in range(n):
        for task in tasks:
            runs += [(task, v, seed) for v in rng.sample(variants, len(variants))]
    return runs


def useful_variants(names: list[str], cfg: Config) -> list[str]:
    """Drop variants that switch off something this provider does not have."""
    return [n for n in names if not VARIANTS.get(n) or replace(cfg, **VARIANTS[n]) != cfg]


def hit_quota(row: dict) -> bool:
    messages = [row["error"] or ""] + [e.get("message") or "" for e in row["events"]]
    return any("quota" in m for m in messages)


async def replay(events, page: Page) -> None:
    """Deliver a recorded utterance as the Mac helper would."""
    start = time.monotonic()
    for t, kind, text in events:
        await asyncio.sleep(start + t - time.monotonic())
        page.on_message({"type": kind, "text": text, "size": 0}, b"")


async def trial(
    chrome: Chrome, cfg: Config, task: Task, variant: str, seed: int, release_s: float, speak=None
) -> dict:
    """`speak(page)` delivers the utterance; by default a scripted one is replayed."""
    trace = Trace()
    page = await chrome.page(seed, code=secrets.token_hex(4))
    # A budget per trial also stops a misbehaving one early.
    cfg = replace(cfg, **VARIANTS.get(variant, {}))
    client = make_client(cfg, whole_responses=variant in BASELINES)
    speech_over = asyncio.Event()
    background = []

    async def shift() -> None:
        await speech_over.wait()
        await asyncio.sleep(shift_delay(seed))
        trace.mark("page_shifted")
        await page.evaluate("shift()")

    try:
        await client.connect()  # before the clock starts, for every variant
        if task.shifts:
            background.append(asyncio.create_task(shift()))
        if speak is None:
            events = timeline(task, seed, release_s)

            async def speak(page: Page) -> None:
                await replay(events, page)

        if variant in BASELINES:
            slot: LatestSlot[Frame] = LatestSlot()
            final, request = asyncio.Event(), []

            def receive(m: dict, payload: bytes) -> None:
                if m["type"] == "frame":
                    slot.put(Frame(m["seq"], m["t_ns"], m["width"], m["height"], m["scale"], payload))
                elif m["type"] == "talk_end":
                    trace.mark("talk_end")
                    speech_over.set()
                elif m["type"] == "final":
                    request.append(m["text"])
                    final.set()

            page.on_message = receive
            await page.start_frames()
            await slot.wait_newer(-1)
            await speak(page)
            await final.wait()
            await asyncio.wait_for(
                run_baseline(client, slot, request[0], page, trace, BASELINES[variant], cfg.normalized),
                TIMEOUT_S,
            )
        else:
            agent = Agent(cfg, page, client, trace)
            background.append(asyncio.create_task(agent.run()))
            await asyncio.sleep(0)
            deliver = page.on_message

            def receive(m: dict, payload: bytes) -> None:
                if m["type"] == "talk_end":
                    speech_over.set()
                deliver(m, payload)

            page.on_message = receive
            await page.start_frames()
            await agent.slot.wait_newer(-1)
            await speak(page)
            async with asyncio.timeout(TIMEOUT_S):
                while not any(e["name"] in ("done", "status") for e in trace.events):
                    if background[-1].done():
                        background[-1].result()
                    await asyncio.sleep(0.005)
        error = next((e["message"] for e in trace.events if e["name"] == "status"), None)
    except (TimeoutError, StreamInterrupted, ParseError, CommandFailed, BudgetExceeded) as e:
        error = f"{type(e).__name__}: {e}"
    finally:
        for t in background:
            t.cancel()
        await asyncio.gather(*background, return_exceptions=True)
    await asyncio.sleep(0.15)  # let the page report the last action
    row = measure(task, variant, seed, cfg, trace, page.log, client, error)
    await client.close()
    await page.dispose()
    return row


def measure(task, variant, seed, cfg, trace, log, client, error) -> dict:
    # No talk_end means setup failed before any speech: a failed trial with no timings.
    end = next((e["t_ns"] for e in trace.events if e["name"] == "talk_end"), 0)
    executed = [e for e in trace.events if e["name"] == "executed" and e["kind"] != "move"]
    ok, wrong = judge(task.expected, [event for _, event in log])
    guess = next((e["name"][12:] for e in trace.events if e["name"].startswith("speculation_")), None)
    return {
        "task": task.name,
        "variant": variant,
        "seed": seed,
        "model": cfg.model,
        "ok": ok,
        "wrong": wrong,
        "log": [event for _, event in log],
        "first_action_ms": round((executed[0]["t_ns"] - end) / 1e6, 1) if executed else None,
        "complete_ms": round((log[-1][0] - end) / 1e6, 1) if ok else None,
        "guess": guess,
        "requests": sum(e["name"] in ("infer_start", "warm_start") for e in trace.events),
        "answers": [e["text"] for e in trace.events if e["name"] == "answer"],
        "input_tokens": client.usage.input,
        "cached_tokens": client.usage.cached,
        "output_tokens": client.usage.output,
        # Reservations cover responses still running when the trial ended.
        "cost_usd": client.usage.cost_usd + client.usage.reserved_usd,
        "error": error,
        "events": [{**e, "t_ms": round((e["t_ns"] - end) / 1e6, 1)} for e in trace.events],
    }


async def main_async(args) -> Path:
    cfg = Config.load(model=args.model)
    runs = order_of_runs(args.tasks, useful_variants(args.variants, cfg), args.n)
    runs = [r for r in runs if r[1] != "no_validate" or TASKS[r[0]].shifts]
    path = RESULTS / f"{datetime.now():%Y%m%d-%H%M%S}-{args.model}{args.tag}.jsonl"
    spent, finished, began = 0.0, 0, time.monotonic()
    refused, open_again = 0, asyncio.Event()
    open_again.set()
    gate = asyncio.Semaphore(args.parallel)

    async with Chrome() as chrome:
        with open(path, "w", buffering=1) as out:

            async def one(task: str, variant: str, seed: int) -> None:
                nonlocal spent, finished, refused
                async with gate:
                    if spent >= args.budget:
                        return
                    while True:
                        await open_again.wait()
                        row = await trial(chrome, cfg, TASKS[task], variant, seed, args.release)
                        spent += row["cost_usd"]
                        if not hit_quota(row):
                            break
                        # Our account's limit says nothing about the agent: wait, then repeat.
                        refused += 1
                        if refused > MAX_REFUSED:
                            raise SystemExit("Stopped: the API quota keeps running out.")
                        if open_again.is_set():
                            open_again.clear()
                            asyncio.get_running_loop().call_later(QUOTA_WAIT_S, open_again.set)
                    finished += 1
                    out.write(json.dumps(row) + "\n")
                    print(f"{time.monotonic() - began:4.0f}s {finished}/{len(runs)} {task:10} {variant:16} {'ok ' if row['ok'] else 'BAD'} "
                          f"{row['first_action_ms']} ms  {row['error'] or ''}", flush=True)  # fmt: skip

            await asyncio.gather(*(one(*r) for r in runs))
    print(
        f"\n{finished} of {len(runs)} trials, about ${spent:.3f} at list price, {refused} repeated after quota errors\n{path}"
    )
    if finished < len(runs):
        print("Stopped early: budget reached.")
    return path


def main() -> None:
    every = [*BASELINES, *VARIANTS]
    p = argparse.ArgumentParser(prog="bench.run")
    p.add_argument("--n", type=int, default=20, help="trials per task and variant")
    p.add_argument("--model", default=Config.model)
    p.add_argument("--tasks", nargs="+", choices=list(TASKS), default=list(TASKS))
    p.add_argument("--variants", nargs="+", choices=every, default=every)
    p.add_argument("--parallel", type=int, default=3)
    p.add_argument("--release", type=float, default=RELEASE_S, help="seconds from last word to key release")
    p.add_argument("--budget", type=float, default=1.0, help="stop after spending about this many USD")
    p.add_argument("--tag", default="", help="added to the result file name")
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
