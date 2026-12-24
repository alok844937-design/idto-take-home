# AI use

I used Claude (chat) through the whole assignment: to read the starter pack with me, to draft code, tests and documents, and to debug my setup. I pasted every block into VS Code myself, ran every test on my own machine, and read each change before committing it.

## Prompts that mattered most

1. **"Here is the zip, tell me exactly what needs doing."** Claude tallied `support/service.log` per submission id (requests, charges and outcomes), which showed the 44 charges for 18 businesses and the root causes. I then checked the key log lines myself: 64 to 83 (E214 charged), 132 to 176 (KeyError, charge booked before the 500) and 279 to 308 (provider 503).
2. **"Build the Part 1 wrapper in small steps, with a test for every row of the outcome table."** That gave `wrapper/app.py` and `tests/test_wrapper.py`.
3. **"Fix `service/app.py`, with one regression test per root cause that fails on the original code on a behaviour assertion, not an import error."** I ran the before and after runs myself. They are in the README.
4. **"Design a retry policy that can never double charge, given that the provider bills throttled requests and may bill a request that timed out."** That gave the retry table in the README and `tests/test_wrapper_reliability.py`.

## Where the AI was wrong or risky

- **My environment.** The first setup steps assumed `python3` was good enough. Mine is pyenv's 3.10.16, and the brief needs 3.11+. I caught it with `python3 --version` and installed 3.12 with Homebrew just for this repo. Later, with the venv active, plain `pytest` still ran from pyenv 3.10 and failed with an `httpx2` ImportError. The traceback path (`.pyenv/versions/3.10.16/...`) showed it was the wrong Python. Since then I run `.venv/bin/python -m pytest`.
- **X-Call-Id after a timeout.** The provider docs say to retry with a new `X-Call-Id` after a timeout. The design Claude gave reuses the same key for the same submission. I treated this as a risk and checked the reasoning before keeping it. Per the docs, a key is only stored once its answer is delivered, so after a timeout the old key behaves exactly like a new one and costs the same. In the mock, which stores the key before it stalls, reusing it saves a billed lookup. The deviation is written down in the README.
- **The Part 3 "before" run.** `git checkout <commit> -- file` also stages the original file. If I had committed straight after, the original code would have gone in over the fix. I caught it in `git status` and restored with `git checkout HEAD -- starter/service/app.py` before committing anything else.

## What I did not delegate

- Running the tests and deciding when a step was done. Nothing was committed on a red run.
- Checking the RCA numbers and log line references against `support/service.log`.
- The credits in the RCA and the customer reply. They are a proposal. In a real company billing would approve them.
- Commit history: I made every commit myself, one per step, with no squashing.
