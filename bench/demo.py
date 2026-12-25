"""Record the demo video: python -m bench.demo --out demo/slipstream.mp4

Each task is spoken once per side into the real recognizer, and what happened is replayed
side by side at real speed, aligned on the start of speech. One take per side, whatever
the outcome.
"""

import argparse
import asyncio
import base64
import subprocess
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from slipstream.config import Config
from slipstream.helper import Helper

from .chrome import Chrome
from .run import trial
from .speech import SPOKEN, Listener, prepare_recording
from .tasks import RELEASE_S, TASKS

W, H, FPS = 1920, 1080, 30
PANEL_W, PANEL_H = 912, 570
SIDES = (("baseline_batched", "Traditional loop"), ("full", "Slipstream"))
TITLES = {
    "menu": "Multi-step: a menu that has to open first",
    "moving": "The page moves the button before the click lands",
    "correction": "Changing your mind mid-sentence",
    "form": "Several actions from one sentence",
    "click": "A single click",
}
INK, DIM, BACK, GOOD, BAD = (240, 242, 245), (150, 158, 170), (16, 19, 26), (74, 222, 128), (248, 113, 113)


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype("/System/Library/Fonts/HelveticaNeue.ttc", size, index=1 if bold else 0)


class Take:
    def __init__(
        self, row: dict, frames: list[tuple[int, bytes]], heard: list[tuple[float, str, str]]
    ) -> None:
        start = next(t for t, kind, _ in heard if kind == "talk_start")
        self.row = row
        self.frames = [((t / 1e9) - start, jpeg) for t, jpeg in frames]
        self.words = [(t - start, text) for t, kind, text in heard if kind in ("partial", "final")]
        self.end = next(t for t, kind, _ in heard if kind == "talk_end") - start
        self.clicks = [
            (self.end + e["t_ms"] / 1000, e["x"], e["y"])
            for e in row["events"] if e["name"] == "executed" and e["kind"] == "click"
        ]  # fmt: skip
        self.first = self.end + row["first_action_ms"] / 1000 if row["first_action_ms"] is not None else None
        last = [t for t, *_ in self.clicks] + [self.end + e["t_ms"] / 1000 for e in row["events"]]
        self.finish = max(last)
        self._image: tuple[bytes, Image.Image] | None = None

    def screen(self, t: float) -> Image.Image:
        jpeg = next((j for at, j in reversed(self.frames) if at <= t), self.frames[0][1])
        if self._image is None or self._image[0] is not jpeg:
            pixels = cv2.cvtColor(cv2.imdecode(np.frombuffer(jpeg, np.uint8), 1), cv2.COLOR_BGR2RGB)
            self._image = jpeg, Image.fromarray(pixels).resize((PANEL_W, PANEL_H), Image.LANCZOS)
        return self._image[1].copy()


def draw(title: str, takes: list[Take], t: float) -> np.ndarray:
    img = Image.new("RGB", (W, H), BACK)
    d = ImageDraw.Draw(img)
    d.text((W / 2, 62), title, INK, font(46, True), anchor="mm")
    said = next((text for at, text in reversed(takes[1].words) if at <= t), "")
    d.text((W / 2, 142), f"“{said}”" if said else "…", INK if said else DIM, font(40), anchor="mm")
    speaking = t < takes[1].end
    d.text((W / 2, 194), "speaking" if speaking else "finished speaking", DIM, font(26), anchor="mm")
    for i, (take, (_, name)) in enumerate(zip(takes, SIDES)):
        x, y = 32 + i * (PANEL_W + 32), 292
        d.text((x, 256), name, INK, font(34, True), anchor="lm")
        panel = take.screen(t)
        mark = ImageDraw.Draw(panel)
        for at, cx, cy in take.clicks:
            if 0 <= t - at < 0.9:
                px, py, r = cx * PANEL_W / 1280, cy * PANEL_H / 800, 10 + 26 * (t - at)
                mark.ellipse((px - r, py - r, px + r, py + r), outline=(239, 68, 68), width=4)
        img.paste(panel, (x, y))
        waited = t - take.end
        if take.first is not None and t >= take.first:
            text, color = f"first action after {take.row['first_action_ms'] / 1000:.2f} s", INK
        elif waited >= 0:
            text, color = f"waiting {waited:.2f} s", DIM
        else:
            text, color = "listening", DIM
        d.text((x, y + PANEL_H + 48), text, color, font(38, True), anchor="lm")
        if t >= take.finish:
            ok = take.row["ok"]
            clicked = ", ".join(take.row["log"]) or "nothing"
            verdict = "correct" if ok else f"wrong: it did “{clicked}”"
            d.text((x, y + PANEL_H + 100), verdict, GOOD if ok else BAD, font(32), anchor="lm")
    note = "Real speed · recorded speech into on-device recognition · same Gemini model, prompt and page on both sides"
    d.text((W / 2, H - 34), note, DIM, font(24), anchor="mm")
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)


def card(lines: list[tuple[str, int, bool]], seconds: float) -> list[np.ndarray]:
    img = Image.new("RGB", (W, H), BACK)
    d = ImageDraw.Draw(img)
    y = H / 2 - sum(size * 1.7 for _, size, _ in lines) / 2
    for text, size, bold in lines:
        d.text((W / 2, y + size * 0.85), text, INK if bold else DIM, font(size, bold), anchor="mm")
        y += size * 1.7
    return [cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)] * int(seconds * FPS)


def sound_for(name: str, folder: Path, voices: Path | None) -> Path:
    """The person's recording of a task, or a macOS voice if no recordings are given."""
    if voices is None:
        audio = folder / f"{name}.aiff"
        subprocess.run(["say", "-v", "Samantha", "-o", audio, SPOKEN[name]], check=True)
        return audio
    recordings = [
        p for p in voices.glob(f"{name}.*") if p.suffix.lower() in {".m4a", ".wav", ".aiff", ".mp3", ".caf"}
    ]
    if len(recordings) != 1:
        raise SystemExit(f"Expected one recording named {name} in {voices}, found {len(recordings)}.")
    audio = folder / f"{name}.wav"
    prepare_recording(recordings[0], audio)
    return audio


async def record(
    tasks: list[str], folder: Path, seed: int, voices: Path | None
) -> list[tuple[str, list[Take], Path]]:
    sounds = {name: sound_for(name, folder, voices) for name in tasks}  # fail before anything starts
    cfg = Config.load()
    helper = Helper()
    ready = asyncio.Event()
    helper.on_message = lambda m, payload: ready.set()
    await helper.launch(("--speech-only",))
    reading = asyncio.create_task(helper.run())
    scenes = []
    try:
        await asyncio.wait_for(ready.wait(), 60)
        listener = Listener(helper)
        async with Chrome() as chrome:
            for name in tasks:
                audio = sounds[name]
                takes = []
                for variant, _ in SIDES:
                    recorded: list = []

                    async def speak(page) -> None:
                        page.recording = recorded
                        shot = await page.call("Page.captureScreenshot", format="jpeg", quality=85)
                        recorded.append((time.monotonic_ns(), base64.b64decode(shot["data"])))
                        await listener.play(audio, page.on_message, RELEASE_S)

                    row = await trial(chrome, cfg, TASKS[name], variant, seed, RELEASE_S, speak=speak)
                    takes.append(Take(row, recorded, list(listener.heard)))
                    print(
                        name,
                        variant,
                        "ok" if row["ok"] else "BAD",
                        row["first_action_ms"],
                        row["error"] or "",
                        flush=True,
                    )
                scenes.append((name, takes, audio))
    finally:
        reading.cancel()
        await helper.close()
    return scenes


def render(scenes, out: Path, person: bool) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    silent = out.with_suffix(".silent.mp4")
    video = cv2.VideoWriter(str(silent), cv2.VideoWriter_fourcc(*"avc1"), FPS, (W, H))
    count, sounds = 0, []

    def put(frames) -> None:
        nonlocal count
        for f in frames:
            video.write(f)
            count += 1

    put(
        card(
            [
                ("Slipstream", 92, True),
                ("A Mac agent that starts working before you finish speaking", 40, False),
            ],
            3,
        )
    )
    for name, takes, audio in scenes:
        put(card([(TITLES[name], 60, True)], 1.6))
        sounds.append(f"{audio}@{count / FPS:.3f}")
        length = max(t.finish for t in takes) + 1.8
        put(draw(TITLES[name], takes, i / FPS) for i in range(int(length * FPS)))
    put(card([(f"Recorded in a test browser with {'a real' if person else 'a synthetic'} voice", 48, True),
              ("Live control of a real Mac desktop has not been tested yet", 36, False),
              ("Method and full results: BENCHMARKS.md", 36, False)], 4))  # fmt: skip
    video.release()
    subprocess.run(
        ["swift", str(Path(__file__).parent / "mux.swift"), str(silent), str(out), *sounds], check=True
    )
    silent.unlink()
    print(f"{count / FPS:.0f} s of video")


def main() -> None:
    p = argparse.ArgumentParser(prog="bench.demo")
    p.add_argument("--out", type=Path, default=Path("demo/slipstream.mp4"))
    p.add_argument("--tasks", nargs="+", choices=list(TASKS), default=["menu", "moving", "correction"])
    p.add_argument("--voices", type=Path, help="folder with your own recordings, named after the tasks")
    p.add_argument("--seed", type=int, default=3)
    args = p.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        render(
            asyncio.run(record(args.tasks, Path(folder), args.seed, args.voices)),
            args.out,
            person=args.voices is not None,
        )


if __name__ == "__main__":
    main()
