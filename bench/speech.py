"""Real on-device speech recognition, driven by spoken audio files.

python -m bench.speech --n 6

Each phrase is spoken by macOS voices into a file, which the Mac helper plays into Apple's
on-device recognizer at normal speed. The words it reports drive the agent (or a baseline)
in the test page. No microphone is involved, and the helper runs in a mode that needs only
the Speech Recognition permission.
"""

import argparse
import asyncio
import json
import subprocess
import tempfile
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

from slipstream.config import Config
from slipstream.helper import Helper

from .chrome import Chrome
from .run import RESULTS, hit_quota, trial
from .tasks import RELEASE_S, TASKS

VOICES = ("Samantha", "Daniel", "Rishi")
SPOKEN = {name: task.spoken for name, task in TASKS.items()}
SPOKEN["correction"] = "click the Archive button [[slnc 600]] no wait, click Reply instead"


def trim_silence(source: Path, target: Path) -> None:
    """Cut the silence before and after the words in a WAV file, keeping 50 ms on each side."""
    with wave.open(str(source)) as w:
        params, data = w.getparams(), w.readframes(w.getnframes())
    samples = np.frombuffer(data, "<i2").reshape(-1, params.nchannels)
    step = params.framerate // 100
    loudness = [
        np.sqrt(np.mean(samples[i : i + step].astype(float) ** 2)) for i in range(0, len(samples), step)
    ]
    heard = np.flatnonzero(np.array(loudness) > 0.08 * np.percentile(loudness, 98))
    first, last = max(0, heard[0] - 5) * step, (heard[-1] + 6) * step
    with wave.open(str(target), "wb") as w:
        w.setparams(params)
        w.writeframes(samples[first:last].tobytes())


def prepare_recording(source: Path, target: Path) -> None:
    """Turn a recording in any format macOS can read into a trimmed WAV file."""
    raw = target.with_suffix(".raw.wav")
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@44100", "-c", "1", source, raw], check=True)
    trim_silence(raw, target)
    raw.unlink()


class Listener:
    """Plays a phrase and passes on what the recognizer reports."""

    def __init__(self, helper: Helper) -> None:
        self._helper = helper
        self.heard: list[tuple[float, str, str]] = []

    async def play(self, path: Path, deliver, release_s: float) -> None:
        self.heard = []
        spoken, finished = asyncio.Event(), asyncio.Event()

        def receive(m: dict, payload: bytes) -> None:
            self.heard.append((time.monotonic(), m["type"], m.get("text", "")))
            if m["type"] == "audio_end":
                spoken.set()
                return
            deliver(m, payload)
            if m["type"] == "final":
                finished.set()

        self._helper.on_message = receive
        self._helper.post("play", path=str(path))
        async with asyncio.timeout(20):
            await spoken.wait()
            await asyncio.sleep(release_s)
            self._helper.post("release")
            await finished.wait()

    def timing(self) -> dict:
        at = {kind: t for t, kind, _ in self.heard}
        partials = [(t, text) for t, kind, text in self.heard if kind == "partial"]
        final = self.heard[-1][2]
        settled = next((t for t, text in partials if text.lower() == final.lower()), at["final"])
        return {
            "heard": final,
            "last_word_after_audio_ms": round((settled - at["audio_end"]) * 1000, 1),
            "final_after_release_ms": round((at["final"] - at["talk_end"]) * 1000, 1),
            "partials": len(partials),
        }


async def main_async(args) -> None:
    cfg = Config.load(model=args.model)
    folder = Path(tempfile.mkdtemp(prefix="slipstream-speech-"))
    path = RESULTS / f"{datetime.now():%Y%m%d-%H%M%S}-{args.model}-speech.jsonl"
    helper = Helper()
    ready = asyncio.get_running_loop().create_future()

    def permissions(m: dict, payload: bytes) -> None:
        if m["type"] == "permissions" and not ready.done():
            ready.set_result(m)

    helper.on_message = permissions
    await helper.launch(("--speech-only",))
    reading = asyncio.create_task(helper.run())
    spent = 0.0
    try:
        answer = await asyncio.wait_for(ready, 60)
        if not all(v for k, v in answer.items() if k not in ("type", "size")):
            raise SystemExit(f"Speech recognition is not available: {answer}")
        listener = Listener(helper)
        async with Chrome() as chrome:
            with open(path, "w", buffering=1) as out:
                for i in range(args.n):
                    voice = VOICES[i % len(VOICES)]
                    for name in args.tasks:
                        audio = folder / f"{name}-{voice}.aiff"
                        if not audio.exists():
                            subprocess.run(["say", "-v", voice, "-o", audio, SPOKEN[name]], check=True)
                        for variant in args.variants if i % 2 else args.variants[::-1]:
                            if spent >= args.budget:
                                return
                            row = await trial(
                                chrome, cfg, TASKS[name], variant, i, RELEASE_S,
                                speak=lambda page: listener.play(audio, page.on_message, RELEASE_S),
                            )  # fmt: skip
                            spent += row["cost_usd"]
                            if hit_quota(row):
                                print("quota reached, trial not recorded", flush=True)
                                await asyncio.sleep(30)
                                continue
                            row |= {"voice": voice, **listener.timing()}
                            out.write(json.dumps(row) + "\n")
                            print(f"{name:10} {voice:9} {variant:16} {'ok ' if row['ok'] else 'BAD'} "
                                  f"first {row['first_action_ms']} ms, final text after {row['final_after_release_ms']} ms, "
                                  f"guess {row['guess']}, heard {row['heard']!r} {row['error'] or ''}", flush=True)  # fmt: skip
    finally:
        reading.cancel()
        await helper.close()
        print(f"about ${spent:.3f} at list price\n{path}")


def main() -> None:
    p = argparse.ArgumentParser(prog="bench.speech")
    p.add_argument("--n", type=int, default=6, help="rounds; voices rotate")
    p.add_argument("--model", default=Config.model)
    p.add_argument("--tasks", nargs="+", choices=list(TASKS), default=["click", "menu", "correction"])
    p.add_argument("--variants", nargs="+", default=["full", "baseline_batched"])
    p.add_argument("--budget", type=float, default=0.6)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
