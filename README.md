# Slipstream

A voice-driven computer-use agent for the Mac that starts working before you finish speaking.

Most computer-use agents take a screenshot, wait for the model, act, and repeat. Slipstream
runs four loops at once (observe, listen, infer, execute), so by the time you stop talking
the model has usually seen the screen and is already answering.

**Median time from end of speech to first action, scripted speech, 10 trials per cell:**

| Task | Slipstream | One action per screenshot | Whole response per screenshot |
|---|---|---|---|
| Click a button | **0.47 s** | 1.20 s | 1.22 s |
| Fill in a form | **0.43 s** | 0.83 s | 1.15 s |
| Menu, then item | **0.42 s** | 1.30 s | 1.20 s |
| Correction mid-sentence | **0.43 s** | 1.30 s | 1.22 s |
| Button that moves | **0.53 s** | 1.10 s | 1.18 s |

With real speech recognition the medians were 0.66–0.69 s against 1.02–1.28 s, and two of nine plain
clicks went wrong after a misheard word.

All three use the same model, prompt and page. Method, failures, costs and results with real
speech recognition are in [BENCHMARKS.md](BENCHMARKS.md). How it works is in
[ARCHITECTURE.md](ARCHITECTURE.md).

**Demo:** [demo/slipstream.mp4](demo/slipstream.mp4), 34 seconds, one take per side at real speed.

## What has and has not been tested

| Part | Status |
|---|---|
| The four loops, click validation, interruption, budget | Automated tests and real model runs |
| Acting on a page | Real model, real Chrome page (headless) |
| Speech recognition | Apple's on-device recognizer, fed with synthetic-voice audio files |
| **Microphone, live screen capture, real mouse and keyboard, talk key, overlay** | **Written and compiled, not yet run end to end** |
| OpenAI models | Client passes tests against a fake server; never run against the real API |

## Requirements

- Apple silicon Mac, macOS 15 or later (developed on 27.3)
- Xcode Command Line Tools (`xcode-select --install`)
- [uv](https://docs.astral.sh/uv/)
- Google Chrome, for the benchmark
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)

## Setup

```bash
uv sync
```

```bash
cp .env.example .env
```

Put your key in `.env`, then run the tests. They need no key, network or permissions.

```bash
uv run pytest
```

## Run the benchmark

It opens its own headless Chrome and never touches your mouse.

```bash
uv run python -m bench.run --n 5 --variants full baseline baseline_batched --budget 1
```

```bash
uv run python -m bench.report bench/results/<file>.jsonl
```

With real speech recognition (needs the native helper and the Speech Recognition permission):

```bash
native/build.sh
```

```bash
uv run python -m bench.speech --n 3
```

## Run it on your Mac (experimental)

This path has not been tested end to end. Build the helper, then check permissions:

```bash
native/build.sh
```

```bash
uv run python -m slipstream doctor
```

Slipstream needs Screen Recording, Microphone, Speech Recognition, and control of the apps it
should operate. On macOS 27.3 that last one is **System & App Protection Override**; pick
**Choose Apps** and allow only what you need. `doctor` asks for Chrome by default; use
`--app <bundle id>` for others. The helper is signed ad hoc, so macOS may ask again after a rebuild.

```bash
uv run python -m slipstream run
```

Hold **Control+Option+S** and speak. **Esc** stops everything.

## Privacy and safety

- While you hold the talk key, and while a request is running, screenshots and the recognized
  text go to the model provider. On Gemini's free tier Google may use them to improve its products.
- Speech is recognized on the Mac. Audio is not uploaded.
- Commands that could send, delete, buy or submit wait for a tap of the talk key. Pressing Return
  and unrecognized clicks count too, unless the request makes them harmless. This is a set of
  word rules, not a guarantee.
- Text on the screen is described to the model as content, not instructions. That reduces the
  risk of prompt injection; it does not remove it.
- A session stops at $0.50 of estimated usage. Change it with `SLIPSTREAM_BUDGET_USD`.
- The API key is read from `.env`, which git ignores.
