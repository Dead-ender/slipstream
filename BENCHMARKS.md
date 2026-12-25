# Benchmarks

Measured on 24 December 2026 on an Apple M6 MacBook Pro (16 GB, macOS 27.3) from India, with
`gemini-4-live` on the free tier. Raw data for every trial, including failures, is in
[`bench/results/`](bench/results).

## Summary

Scripted speech, 10 trials per cell, final code:

- Median first action after speech ends: **0.42–0.53 s**, against 0.83–1.30 s for the two
  sequential loops on the same model.
- Slipstream completed all 70 of its trials with everything switched on. 69 of them acted in under
  1 s; the slowest took 1.40 s.
- When the page moved its buttons, Slipstream clicked the right one in 20 of 20 trials. The two
  sequential loops managed 0 of 20.
- The price is tokens: 1.7 to 10.7 times the cost of the leaner sequential loop.

## What is measured

**First action:** from the talk key coming up to the first command being delivered to the page.
**Complete:** until the page reports the final correct event, successful trials only.
**Success:** the page saw exactly the expected events, in order, and no others. Hitting a wrong
button first counts as a failure, even if the right one follows.

**Scripted speech.** Words arrive one by one, 0.32–0.48 s apart, and the key comes up 0.3 s after
the last word. Every variant gets identical timing for the same trial number. The words themselves
arrive with no recognition delay; the [real recognition](#with-real-speech-recognition) section
removes that advantage.

**The page** is a real web page in headless Chrome with shuffled buttons, a menu and a form. The
agent sees streamed frames and sends real input events.

**The baselines** are the usual loop: wait for the full request, send a screenshot, wait for the
whole response, act, repeat.

- *One action* runs one command per screenshot, the classic design.
- *Whole response* runs every command in a response, which is a stronger competitor.

Both use the same model, prompt and page. They start with the connection already open and read the
newest frame without paying for a screenshot, so the comparison leans in their favor. Neither checks
targets before clicking.

Variants run in random order within each block, three trials at a time. Each page carries a random
code so that no variant benefits from another's cached screenshot.

## Main results

| Task | Variant | Success | First action, median (ms) | Slowest | Complete, median (ms) | Input tokens | USD per 1,000 tasks |
|---|---|---|---|---|---|---|---|
| Click | One action | 10/10 | 1204 | 1520 | 1204 | 7,192 | 8.6 |
|  | Whole response | 10/10 | 1215 | 1683 | 1215 | 3,451 | 4.1 |
|  | **Slipstream** | 10/10 | **474** | 787 | **473** | 6,196 | 7.1 |
| Correction | One action | 10/10 | 1297 | 1741 | 1297 | 7,641 | 9.0 |
|  | Whole response | 10/10 | 1224 | 1511 | 1224 | 3,461 | 4.1 |
|  | **Slipstream** | 10/10 | **431** | 630 | **431** | 21,681 | 24.4 |
| Form | One action | 10/10 | 833 | 1209 | 8018 | 42,159 | 48.9 |
|  | Whole response | 10/10 | 1151 | 2220 | 1182 | 3,475 | 4.6 |
|  | **Slipstream** | 10/10 | **426** | 906 | **559** | 42,577 | 49.4 |
| Menu | One action | 10/10 | 1302 | 2575 | 2661 | 12,497 | 15.6 |
|  | Whole response | 10/10 | 1197 | 2168 | 3009 | 7,610 | 8.8 |
|  | **Slipstream** | 10/10 | **419** | 594 | **1874** | 20,064 | 22.6 |
| Moving button | One action | 0/10 | 1096 | 2230 | – | 47,272 | 51.2 |
|  | Whole response | 0/10 | 1183 | 1742 | – | 3,451 | 4.0 |
|  | **Slipstream** | 10/10 | **525** | 1396 | **525** | 6,196 | 7.1 |

The menu gains least in completion time because its second step cannot be guessed: the menu has to
open first. On the moving page the one-action loop reached the right button after a first miss in
4 of 10 trials, and in some of those went on clicking it, which is why it is so expensive there.

## What each technique contributes

Click task, 10 trials each, one technique switched off at a time. The last column is the same test
on an earlier version of the code, before a round of fixes.

| Variant | Success | First action, median (ms) | Slowest | USD per 1,000 | Median, earlier run |
|---|---|---|---|---|---|
| Everything on | 10/10 | 438 | 580 | 7.1 | 453 |
| New connection per request | 10/10 | 1346 | 2096 | 4.0 | 1402 |
| Guess only after a 0.25 s pause | 10/10 | 669 | 982 | 7.1 | 682 |
| No guessing | 10/10 | 693 | 1030 | 4.0 | 664 |
| No early screenshot | 10/10 | 638 | 970 | 6.6 | 470 |

- **One open connection** saves about 0.9 s in both runs, the largest effect by far. Switching it
  off also switches off the early screenshot.
- **Guessing at every word** saves about 0.2 s in both runs.
- **Sending the screenshot early** is unclear: it saved 0.2 s in this run and nothing in the earlier
  one. It needs more trials before anyone should claim it helps.
- **Running commands as they stream** does not apply: Gemini Live returns the plan in one piece.

Checking the target before clicking, on the moving page, 10 trials each:

| Variant | Success | First action, median (ms) |
|---|---|---|
| Check on | 10/10 | 434 |
| Check off | 3/10 | 426 |

## Failures and earlier runs

None of Slipstream's trials failed in the runs above. That is not a claim that it cannot fail.
An earlier round, on code before those fixes, is kept in [`earlier-round/`](bench/results/earlier-round):

- **Moving button, 1 of 18 failed:** the page moved 12 ms before the click, too late to be captured.
  Nothing in the later code removes that gap.
- **Ablation, 2 of 50 failed:** the model left the quotation marks off its closing summary and the
  parser discarded the plan. Fixed.
- Its medians were similar: 0.38–0.58 s against 0.99–1.55 s.

A last bug check after these runs fixed problems outside the measured path: confirmation rules, the Mac
helper and error handling. The benchmark was not repeated in full. A 20-trial spot check afterwards
(10 per side) showed Slipstream completing all 10 of its trials in 0.34–0.77 s.

Trials that hit the free tier's quota are repeated and not scored: 14 in this round, all in the
ablation.

## With real speech recognition

The same page and agent, but the words come from Apple's on-device recognizer listening to audio files
played at normal speed. The files use three synthetic macOS voices (American, British and Indian
English). No microphone is involved. 9 trials per cell.

| Task | Variant | Success | First action, median (ms) | Slowest | Complete, median (ms) |
|---|---|---|---|---|---|
| Click | Whole response | 9/9 | 1242 | 1561 | 1242 |
| | **Slipstream** | 7/9 | **693** | 901 | **671** |
| Correction | Whole response | 9/9 | 1275 | 1866 | 1275 |
| | **Slipstream** | 9/9 | **659** | 920 | **659** |
| Menu | Whole response | 9/9 | 1019 | 1536 | 2756 |
| | **Slipstream** | 9/9 | **667** | 958 | **2311** |

- **All 27 Slipstream trials acted in under 1 s**, about 0.2 s slower than with scripted speech.
- **Why slower:** the recognizer reports the last word about 0.33 s after the sound ends, and here the
  key comes up after 0.3 s. The last guess therefore starts at about the same moment as the final
  text arrives, so guessing gains little. The final text itself comes about 30 ms after the key.
- **Two wrong clicks.** The British voice's "Archive" was always heard as "chive". Slipstream still
  found the button in one of three plain clicks and the baseline in all three. With so few trials
  this may be chance, but it may also mean that guessing on partial words makes the agent more
  sensitive to recognition errors.
- **The form task is not included.** In a check of its sentence, none of the three voices had every
  name, place and company transcribed correctly.

## Cost

Costs are list prices with cached input charged in full, so they are upper estimates. The runs
used a free-tier key and were not billed.

Guessing costs about one request per word, and a Live session bills its whole context each time, so
long sentences are the expensive case: the 16-word form request costs about 10.7 times the
whole-response loop. While idle the agent makes no requests at all, which an automated test checks.

## Limits of these results

- 10 trials per cell is enough to see a factor of two, not to compare tails.
- One machine, one network, one day, one model.
- The page is simple, with large and clearly labelled targets.
- **Not included:** live screen capture, macOS input events and the microphone. These have not been
  tested end to end.

## Reproduce

```bash
uv run python -m bench.run --n 10 --variants full baseline baseline_batched --budget 3
```

```bash
uv run python -m bench.run --n 10 --tasks click --variants full guess_after_pause no_ws no_warm no_speculate
```

```bash
uv run python -m bench.run --n 10 --tasks moving --variants full no_validate
```

```bash
uv run python -m bench.speech --n 9
```
