# Stuck log

## 1. Python version (21 Dec, morning)

**Trying to:** set up the venv from the starter README.
**Tried, in order:** `python3 --version` gave 3.10.16. That is my global pyenv Python, which my other projects need, so I did not want to change it.
**Got unstuck:** installed `python@3.12` with Homebrew and built the venv with `/opt/homebrew/bin/python3.12 -m venv starter/.venv`. Nothing else on my machine changed.
**Next time:** pin a per-project version from the start, for example with a `.python-version` file.

## 2. pytest crashed with an httpx2 ImportError (22 Dec, just after midnight)

**Trying to:** run the starter's tests.
**Tried, in order:** activated the venv (the prompt showed `.venv`) and ran `pytest`. `conftest.py` failed: `starlette.testclient requires the httpx2 package`. My first thought was a missing package. Then I read the traceback path: `.pyenv/versions/3.10.16/lib/python3.10/site-packages/...`. pytest was coming from pyenv's shims, not from the venv.
**Got unstuck:** ran the venv's Python directly: `starter/.venv/bin/python -m pip install -r requirements.txt` and `starter/.venv/bin/python -m pytest`. 3 passed.
**Next time:** check `which pytest` and `which python` before trusting an activated venv on a machine with pyenv.

## 3. A clean "before" run for Part 3 (24 Dec, morning)

**Trying to:** show each regression test failing on the original `service/app.py`.
**Tried, in order:** checked the original out of the first commit (`b2e98d7`) and ran the tests. 9 failed, 1 passed, as expected, but the output was hundreds of lines of captured logs, too long for the README. `git status` also showed the original file **staged**, so my next commit would have reverted the fix.
**Got unstuck:** reran with `-q --tb=line --show-capture=no` for a short summary, then `git checkout HEAD -- starter/service/app.py` and confirmed a clean `git status` before the next commit. Earlier the same day I had also run `git add` and then `git push` without a commit in between ("Everything up-to-date"), so I now check `git log --oneline` after every push.
**Next time:** keep the original as `service/app_original.py`, or use `git worktree` for the before run, so the working tree never holds old code.
