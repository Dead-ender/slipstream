# Architecture

## The idea

A sequential agent's delay is the sum of its steps, and it starts counting when you stop
talking. Slipstream moves as much of that work as it can to *before* that moment, and checks
afterwards that the work is still valid.

```
 Mac helper (Swift)                         Agent (Python, asyncio)
┌───────────────────────┐   frames    ┌──────────────────────────────────────────┐
│ screen capture        ├────────────►│ observe → LatestSlot (one frame, newest) │
│   ◄── credits ────────┤             │                    │                     │
│ on-device speech      ├────────────►│ listen  → Intent (text + version)        │
│ talk key, Esc         │   words     │                    ▼                     │
│                       │             │ infer   ⇄ Gemini Live session            │
│ mouse, keyboard  ◄────┤   input     │                    ▼ queue               │
│ status overlay        │             │ execute → check version, age, risk,      │
└───────────────────────┘             │           target pixels → act            │
                                      └──────────────────────────────────────────┘
```

| File | Responsibility |
|---|---|
| `slipstream/state.py` | `LatestSlot`, `Intent`, `Frame` |
| `slipstream/infer.py` | When to call the model, guessing, interruption, multi-step requests |
| `slipstream/execute.py` | Final checks, confirmation, acting |
| `slipstream/validate.py` | Is the target still where the model saw it? |
| `slipstream/gemini_live.py` | Live session client (default) |
| `slipstream/gemini.py`, `model.py`, `http_model.py` | Other providers behind the same interface |
| `slipstream/baseline.py` | The sequential loops used for comparison |
| `native/` | Swift helper: capture, speech, shortcuts, input, overlay |
| `bench/` | Test page, headless Chrome driver, runners, report |

## One request, step by step

1. **Key down.** A fresh Live session is ready or opening. The current screenshot goes in as
   conversation content that does not ask for an answer.
2. **Words arrive.** From the third word on, each new word sends the request so far as a new
   numbered version. The newer version interrupts the older one on the server. Any commands
   that come back are held, not run.
3. **Key up.** If the final words match the last guess, ignoring case and punctuation, its
   commands are released: either already here, or arriving soon. If the plan types text, or is not
   finished yet, the words must match exactly. Otherwise the commands are discarded and the model
   is asked again.
4. **Act.** Each command passes the executor's checks and runs.
5. **More to do?** If the plan ends in `look`, or does not end in `done`, the agent waits for
   the screen to settle (no new frame for 120 ms, at most 600 ms) and asks again with a new
   screenshot and a list of what it has already done.

## The four hard questions

### 1. The screen runs at 30 FPS, the model at about 2

`LatestSlot` holds one frame. A new frame replaces an unread one, so nothing queues and the
reader always gets the newest. Pressure reaches the source too: the helper sends a frame only
when it holds a credit, and keeps just the newest raw frame in between. macOS itself delivers
frames only when the screen changes.

### 2. The UI changes while the model is answering

The executor compares the pixels around the target in the frame the model saw with the newest
frame:

- **Unchanged**: the 48 px patch around the target and the row it sits in both look the same: click.
- **Moved**: find it again by template matching within 250 px. Accept only a score of at least
  0.92 with a clear lead over the runner-up. If the button looks the same but its row changed, as in
  a list with an identical button on every row, search for the whole row instead. Click the new position.
- **Lost**: drop the rest of the plan and look again.

After any action, a click waits until 60 ms have passed, because that action's effect may not
be on the captured screen yet.

**Remaining gap:** a change that has happened but not yet been captured cannot be seen. In an
earlier benchmark round the page moved 12 ms before a click and the wrong button was hit.

### 3. The user changes their mind mid-sentence

`Intent` has a version that goes up whenever the text changes. Every planned command carries
the version it was made for, and the executor drops it if the version is no longer current.
Typing is sent eight characters at a time, so an interruption stops it partway.

### 4. Staying aware without burning credits

Awareness is local; inference is not continuous. Screen changes cost nothing until the user
speaks, and a test confirms that 100 changing frames while idle cause zero requests. During a
request, screenshots are re-sent at most twice a second and only if visibly different.

Guessing is the expensive part: it costs roughly one request per word. See the cost table in
[BENCHMARKS.md](BENCHMARKS.md#cost).

## Decisions worth explaining

**A line-based command language.** One command per line, so a newline means "complete". It is
compact, and with a streaming model the first command can run while the rest are generated.
Gemini Live returns the whole plan in one function call, so that saving does not apply there.

**Screenshots as conversation content, not live video.** Sent through the realtime video input
together with the request, the picture lost the race with the text: none of 7 test clicks landed. As
ordered content it always comes first.

**Function calls are never acknowledged.** Replying "ok" made the model answer the same request
again, billed it twice, and led it to treat abandoned guesses as finished work.

**Numbered requests.** Interruption on the server is not instant, so a late answer to an old
guess can still arrive. The number says which request an answer belongs to.

**No WebRTC.** Capture and speech happen on the same machine as the agent. A Unix socket is
simpler and adds less delay.

**A separate app for permissions.** The helper is an app bundle, so macOS grants permissions to
it and not to the terminal. The talk key is a registered shortcut, which needs no permission,
instead of a keyboard monitor, which could see everything typed.

## Known limits

- The live Mac path has not been run end to end; see the README.
- Only the main display is captured. English recognition only.
- Keyboard shortcuts assume a US key layout.
- The risky-command check is a set of word rules and can miss things.
- Each Live session bills its whole context on every turn, so long sentences cost more per word.
