import json

import httpx2
import pytest

from bench.report import percentile, summarize, table
from bench.run import VARIANTS, order_of_runs
from bench.tasks import TASKS, judge, timeline
from slipstream.baseline import run_baseline
from slipstream.http_model import HttpModelClient, make_openai
from slipstream.metrics import Trace
from slipstream.prompt import request_input, screen_input
from slipstream.state import LatestSlot

from .conftest import make_frame


class FakeHttp:
    """Answers POST /responses, streaming or not, from a list of scripted texts."""

    def __init__(self, *texts):
        self.texts, self.requests = list(texts), []

    def __call__(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        text = self.texts.pop(0)
        response = {
            "id": "r1",
            "object": "response",
            "created_at": 0,
            "model": body["model"],
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "id": "m",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": text, "annotations": []}],
                }
            ],
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 20,
                "total_tokens": 1020,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
            "parallel_tool_calls": False,
            "tool_choice": "auto",
            "tools": [],
        }
        if not body.get("stream"):
            return httpx2.Response(200, json=response)
        events = [
            {
                "type": "response.output_text.delta",
                "delta": c,
                "item_id": "m",
                "output_index": 0,
                "content_index": 0,
                "sequence_number": i,
                "logprobs": [],
            }
            for i, c in enumerate(text)
        ]
        events.append({"type": "response.completed", "response": response, "sequence_number": 999})
        sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})


class Driver:
    def __init__(self):
        self.sent = []

    async def send(self, cmd, x, y):
        self.sent.append(str(cmd))


def rig(cfg, *texts):
    http = FakeHttp(*texts)
    sdk = make_openai(cfg, httpx2.AsyncClient(transport=httpx2.MockTransport(http)))
    slot = LatestSlot()
    slot.put(make_frame())
    return http, HttpModelClient(cfg, sdk), slot


async def test_baseline_uses_same_prompt_and_model(cfg):
    http, client, slot = rig(cfg, 'click 5 5 "Save"\n', 'done "ok"\n')
    await run_baseline(client, slot, "click save", Driver(), Trace(), batched=False)
    first = http.requests[0]
    assert first["model"] == cfg.model
    assert first["input"] == screen_input(slot.get()) + request_input("click save", [])
    assert first["reasoning"] == {"effort": "none"}
    assert not first.get("stream")


async def test_classic_baseline_runs_one_command_per_request(cfg):
    http, client, slot = rig(
        cfg, 'click 5 5 "a"\nclick 6 6 "b"\ndone "x"\n', 'click 6 6 "b"\ndone "x"\n', 'done "x"\n'
    )
    driver = Driver()
    await run_baseline(client, slot, "click a then b", driver, Trace(), batched=False)
    assert driver.sent == ['click 5 5 "a"', 'click 6 6 "b"']
    assert len(http.requests) == 3
    assert 'click 5 5 "a"' in http.requests[1]["input"][-1]["content"][0]["text"]


async def test_batched_baseline_runs_the_whole_response(cfg):
    http, client, slot = rig(cfg, 'click 5 5 "a"\nclick 6 6 "b"\ndone "x"\n')
    driver = Driver()
    await run_baseline(client, slot, "click a then b", driver, Trace(), batched=True)
    assert len(driver.sent) == 2 and len(http.requests) == 1


async def test_http_client_streams_text_and_counts_usage(cfg):
    _, client, _ = rig(cfg, 'done "ok"\n')
    deltas = [d async for d in client.stream(make_frame(), "go", [], None)]
    assert "".join(deltas) == 'done "ok"\n' and len(deltas) > 1
    assert client.usage.output == 20


def test_replay_word_timing_identical_across_variants():
    task = TASKS["correction"]
    assert timeline(task, seed=3) == timeline(task, seed=3)
    events = timeline(task, seed=3)
    times = [t for t, *_ in events]
    assert times == sorted(times)
    assert events[0][1] == "talk_start" and events[-1][1] == "final"
    assert events[-1][2] == task.spoken


def test_every_variant_sees_every_task_and_seed():
    runs = order_of_runs(["click", "form"], ["full", "baseline"], n=3)
    assert sorted(runs) == sorted(
        (t, v, i) for t in ("click", "form") for v in ("full", "baseline") for i in range(3)
    )
    first_block = runs[:2]
    assert {r[1] for r in first_block} == {"full", "baseline"}


def test_variants_change_one_flag_each():
    full = VARIANTS["full"]
    assert full == {}
    assert VARIANTS["no_warm"] == {"warm": False}


@pytest.mark.parametrize(
    "log,ok,wrong",
    [
        (["Reply"], True, 0),
        (["Archive", "Reply"], False, 1),
        ([], False, 0),
        (["Reply", "Reply"], False, 1),
    ],
)
def test_judge_counts_wrong_actions(log, ok, wrong):
    assert judge(["Reply"], log) == (ok, wrong)


ROWS = [
    {
        "task": "click",
        "variant": "full",
        "model": "m",
        "ok": True,
        "wrong": 0,
        "first_action_ms": 100.0,
        "complete_ms": 110.0,
        "cost_usd": 0.001,
        "requests": 2,
        "guess": "hit",
    },
    {
        "task": "click",
        "variant": "full",
        "model": "m",
        "ok": True,
        "wrong": 0,
        "first_action_ms": 300.0,
        "complete_ms": 310.0,
        "cost_usd": 0.001,
        "requests": 2,
        "guess": "miss",
    },
    {
        "task": "click",
        "variant": "full",
        "model": "m",
        "ok": False,
        "wrong": 1,
        "first_action_ms": None,
        "complete_ms": None,
        "cost_usd": 0.002,
        "requests": 3,
        "guess": None,
    },
]


def test_failed_runs_counted():
    [s] = summarize(ROWS)
    assert s["n"] == 3 and s["success"] == pytest.approx(2 / 3)
    assert s["wrong"] == 1
    assert s["no_action"] == 1


def test_percentiles_known_values():
    assert percentile([1, 2, 3, 4, 5], 50) == 3
    assert percentile([0, 100], 95) == 95
    assert percentile([], 50) is None


def test_report_numbers_match_raw_file(tmp_path):
    raw = tmp_path / "r.jsonl"
    raw.write_text("".join(json.dumps(r) + "\n" for r in ROWS))
    from bench.report import load

    text = table(summarize(load([raw])))
    assert "| click | full | 3 | 67% | 200 |" in text


async def test_baseline_converts_normalized_coordinates(cfg):
    http, client, slot = rig(cfg, 'click 500 250 "Save"\ndone "ok"\n')
    driver = Driver()
    await run_baseline(client, slot, "click save", driver, Trace(), batched=True, normalized=True)
    assert driver.sent == ['click 32 10 "Save"']


def test_variants_that_change_nothing_are_skipped():
    from bench.run import useful_variants
    from slipstream.config import Config

    gemini = Config(api_key="x", model="gemini-3.5-flash-lite")
    assert "no_warm" not in useful_variants(["full", "no_warm", "no_speculate"], gemini)
    assert "no_warm" in useful_variants(["full", "no_warm"], Config(api_key="x", model="gpt-6-luna"))


async def test_batched_baseline_looks_again_when_a_plan_just_ends(cfg):
    http, client, slot = rig(cfg, 'click 5 5 "a"\n', 'done "x"\n')
    driver = Driver()
    await run_baseline(client, slot, "click a", driver, Trace(), batched=True)
    assert len(driver.sent) == 1 and len(http.requests) == 2


def test_request_says_whether_anything_has_been_done():
    from slipstream.prompt import request_text

    assert "Nothing has been done yet" in request_text("click a", [])
    later = request_text("click a", ['click 1 1 "a"'])
    assert "Nothing has been done" not in later and 'click 1 1 "a"' in later


def test_quota_trials_are_repeated_not_scored():
    from bench.run import hit_quota

    refused = {
        "events": [{"name": "infer_error", "message": "HTTP 429: You exceeded your current quota"}],
        "error": None,
    }
    assert hit_quota(refused)
    assert hit_quota({"events": [], "error": "StreamInterrupted: You exceeded your current quota, please"})
    assert not hit_quota(
        {"events": [{"name": "infer_error", "message": "no answer in time"}], "error": "TimeoutError: "}
    )


def test_trial_that_never_started_is_recorded_as_a_failure(cfg):
    from types import SimpleNamespace

    from bench.run import measure
    from slipstream.model import Usage

    client = SimpleNamespace(usage=Usage(cfg.model))
    row = measure(
        TASKS["click"], "full", 0, cfg, Trace(), [], client, "StreamInterrupted: session did not open in time"
    )
    assert row["ok"] is False and row["first_action_ms"] is None and "did not open" in row["error"]


def test_page_works_without_the_benchmark():
    """The live demo opens the same page in an ordinary browser."""
    from bench.chrome import TESTBED

    assert "window.report ?" in TESTBED.read_text()


async def test_baseline_gets_the_same_second_chances(cfg):
    http, client, slot = rig(cfg, 'click 5 5 "a"\nexplode\n', 'done "x"\n')
    driver = Driver()
    await run_baseline(client, slot, "click a", driver, Trace(), batched=True)
    assert len(driver.sent) == 1  # commands before a bad line still count
    http, client, slot = rig(cfg, "explode\n", 'done "x"\n')
    await run_baseline(client, slot, "click a", Driver(), Trace(), batched=True)
    assert len(http.requests) == 2


def test_silence_around_a_recording_is_removed(tmp_path):
    """Leftover silence would give the agent free time before the key comes up."""
    import wave

    import numpy as np

    from bench.speech import trim_silence

    rate = 16000
    noise = np.random.default_rng(0).normal(0, 30, rate * 4)
    noise[rate : rate * 2] += 8000 * np.sin(
        np.arange(rate) * 0.2
    )  # one second of sound, after one of silence
    source = tmp_path / "in.wav"
    with wave.open(str(source), "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", ""))
        w.writeframes(noise.astype("<i2").tobytes())
    trim_silence(source, tmp_path / "out.wav")
    with wave.open(str(tmp_path / "out.wav")) as w:
        assert 1.0 <= w.getnframes() / w.getframerate() <= 1.15
