# Demo voiceover script

`demo/slipstream.mp4` is 34 seconds with synthetic speech. This script is for a longer
walkthrough recorded by a person, about two minutes.

1. **The problem (15 s).** Most computer-use agents take a screenshot, wait for the model, act and
   repeat. The delay starts when you stop talking.
2. **The idea (20 s).** Slipstream watches, listens, thinks and acts at the same time. It guesses the
   request from the first few words and holds the actions until you finish.
3. **Play the video (35 s).** Point out the first-action times, and the scene where the page moves the
   button: Slipstream was slower there, and right.
4. **Results (25 s).** Open BENCHMARKS.md. With scripted speech, 0.42 to 0.53 seconds against 0.83 to 1.30.
   With real speech recognition, 0.66 to 0.69 against 1.02 to 1.28.
5. **What it costs (15 s).** Guessing uses more tokens, over ten times as many on a long sentence.
6. **What is not done (10 s).** Live control of a real Mac desktop has not been tested yet.
