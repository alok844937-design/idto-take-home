# idto take-home: registry wrapper and ticket #5823

Everything runs offline against the mock provider. Built with Python 3.12 (the brief asks for 3.11+).

## What is in here

| Path | What |
|---|---|
| `wrapper/app.py` | Part 1 and 4: the new `/v1/validate` and `/v1/billing` API, with timeouts, retries and a circuit breaker |
| `service/app.py` | Part 3: the fixed `/screen` service. The original is in the first commit, `b2e98d7` |
| `tests/test_wrapper.py` | Every row of the outcome table, submission ids, billing, logs |
| `tests/test_wrapper_reliability.py` | Timeouts, retry policy, total budget, circuit breaker |
| `tests/test_service_regression.py` | One regression test per root cause of the ticket |
| `docs/RCA.md` | Root cause analysis for our engineers |
| `docs/CUSTOMER_REPLY.md` | The reply to Sorrel Capital |
| `docs/API.md` | API doc for a developer at a customer |
| `docs/AI_USE.md`, `docs/STUCK_LOG.md` | How I used AI, and where I got stuck |

## How to run

```bash
python3.12 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
export PYTHONDONTWRITEBYTECODE=1

python -m uvicorn provider.mock_provider:app --port 9000                            # terminal 1: mock provider
PROVIDER_URL=http://127.0.0.1:9000 python -m uvicorn service.app:app --port 8000    # terminal 2: fixed service
PROVIDER_URL=http://127.0.0.1:9000 python -m uvicorn wrapper.app:app --port 8001    # terminal 3: wrapper
python -m pytest                                                                     # 52 tests, no servers needed
```

I use `python -m` everywhere because on my machine pyenv shims took over plain `pytest` even inside the venv (see `docs/STUCK_LOG.md`).

Try the wrapper:

```bash
curl -s localhost:8001/v1/validate -H 'Content-Type: application/json' \
  -H 'X-Org-Id: org_demo' -H 'X-Submission-Id: SUB-1' -d '{"registration_number": "27BRKN2014PC481"}'
curl -s localhost:8001/v1/billing -H 'X-Org-Id: org_demo'
curl -s -X POST localhost:9000/_mode/slow     # then a validate with a new submission id returns REGISTRY_TIMEOUT after about 3.5 s
```

## Design decisions and assumptions

**Request handling**
- I read the raw body and parse it myself instead of using a Pydantic model, so that every bad body returns our 400 envelope rather than FastAPI's 422.
- Validation (header, body, number format) runs before the submission id lookup, as the brief requires.
- `purpose` must be a string if present. A non-string `purpose` is a `MALFORMED_REQUEST`.
- Two requests are "the same body" when they match after trimming and uppercasing `registration_number`, with every other field compared exactly. I compare a sorted JSON fingerprint.

**Provider quirks I handle**
- LLPs come back as snake_case with an ISO date (`entity_name`, `incorp_date: "2017-03-17"`). Other entities come as CamelCase with `DD/MM/YYYY`. Both are accepted. This format change was root cause 1 of the ticket.
- The docs say throttling is HTTP 200 with `E388`. The mock returns HTTP 429. Both map to `REGISTRY_THROTTLED`.
- `E117` (number rejected) maps to `MALFORMED_REQUEST` 400. `E214` and any other `FAILED` map to `REGISTRY_FAILURE` 502. A truncated or unusable 200 is also a `REGISTRY_FAILURE`.

**X-Call-Id (provider dedupe)**
- With a submission id: `sha256(org_id, submission_id, normalised number, generation)`. The org id is in it because provider keys are shared across all our customers, so two customers' `SUB-1` must not collide. Hashing keeps customer ids out of what we send to the provider.
- Without a submission id: a fresh `uuid4` per request. The customer has asked for no dedupe, and each such request is charged anyway.
- `generation` goes up after an error where the provider certainly billed nothing (a `FAILED` answer, 5xx, 429). Otherwise the provider would return its cached `FAILED` answer to every later retry. After an error where it may have billed (an unusable 200, a timeout), the same key is kept, so the retry gets the stored answer for free.
- **Deviation from the provider docs:** they say to retry with a new `X-Call-Id` after a timeout. I reuse the key. Per the docs, a key is stored only once its answer is delivered, so after a timeout the old key behaves like a new one and costs the same. In the mock, which stores the key before stalling, reuse saves a billed lookup.

**Retry policy (Part 4)**

| Provider result | Retried? | Why |
|---|---|---|
| 5xx | Yes, up to 3 attempts in total, pauses of 0.2 s and 0.5 s | It did not answer, so nothing was billed |
| Connection refused | Yes | The request never reached it |
| Timeout (3.5 s per attempt) | No, `REGISTRY_TIMEOUT` 504 | It may have served and billed a `DONE` we never got |
| 429 / `E388` | No, `REGISTRY_THROTTLED` 429 | Every throttled request is billed |
| Anything else | No | A retry will not change the answer |

Each attempt's timeout is `min(3.5 s, what is left of the 11 s budget)`, and no new attempt starts after the budget is spent. All attempts reuse the same `X-Call-Id`.

**Circuit breaker (bonus).** After 5 unhealthy attempts in a row (5xx, timeout, connection error), the wrapper stops calling the provider for 30 seconds and answers `REGISTRY_DOWN` 503. After the cooldown it tries again: one more failure reopens it, one success closes it.

**State.** Charges, submission ids and the breaker live in memory, guarded by a lock. That is fine for one process. In production this would be a database table with a unique key on (org, submission id), and a shared breaker.

**Service fix (Part 3).** The same rules apply to `/screen`. Its response shape is unchanged, with `incorporated_on` still `DD/MM/YYYY`. `/charge-log` is unchanged too, including FastAPI's 422 without `X-Org-Id` and float amounts. `tests/conftest.py` also resets the state I added to the service. It uses `getattr`, so the fixture still works on the original file for the before run.

**Other assumptions**
- The repository is public, as the email asked, even though the brief says private.
- The credits in `docs/RCA.md` and `docs/CUSTOMER_REPLY.md` (INR 240 for Sorrel, INR 18 for Brightferry) are a proposal that billing would need to approve.

## Part 3: regression tests, before and after

**Before** (original `service/app.py` from `b2e98d7`):

```
$ python -m pytest tests/test_service_regression.py -q --tb=line --show-capture=no
FFFFFFFFF.
FAILED tests/test_service_regression.py::test_llp_lookup_returns_company_not_500 - AssertionError: Internal Server Error
FAILED tests/test_service_regression.py::test_failed_lookup_is_not_charged - AssertionError: {'status': 'error', 'error_code': 'REGISTRY_FAILURE', 'message': 'The registry lookup could not b...
FAILED tests/test_service_regression.py::test_batch_retries_of_an_llp_check_are_charged_once - AssertionError: Internal Server Error
FAILED tests/test_service_regression.py::test_retry_with_same_submission_id_is_charged_once - AssertionError: {'status': 'success', 'error_code': None, 'message': 'Company found.', 'data': {'registration_num...
FAILED tests/test_service_regression.py::test_same_submission_id_with_different_body_is_a_conflict - AssertionError: Internal Server Error
FAILED tests/test_service_regression.py::test_logs_have_no_personal_data - assert '27**********481' in 'INFO     regcheck:app.py:43 request received org=org_sorrel submission_id=SRL-1 regi...
FAILED tests/test_service_regression.py::test_number_is_normalised_and_echoed - AssertionError: assert '  27brkn2014pc481 ' == '27BRKN2014PC481'
FAILED tests/test_service_regression.py::test_bad_input_gets_400_envelope_and_no_charge - AssertionError: {"status":"error","error_code":"REGISTRY_FAILURE","message":"The registry lookup could not be com...
FAILED tests/test_service_regression.py::test_throttled_is_429_and_not_charged - AssertionError: {"status":"error","error_code":"REGISTRY_FAILURE","message":"The registry lookup could not be com...
9 failed, 1 passed, 1 warning in 2.34s
```

Every failure is on a behaviour assertion: a 500, `billed: true` on a failure, a missing `replayed`, a full number in the logs, a wrong status code. The one pass is `test_charge_log_shape_is_unchanged`, which guards the `/charge-log` shape and is meant to pass on both.

**After** (fixed code, full suite):

```
$ python -m pytest
tests/test_service_regression.py ..........                                   [ 19%]
tests/test_service_smoke.py ...                                               [ 25%]
tests/test_wrapper.py ...............................                         [ 84%]
tests/test_wrapper_reliability.py ........                                    [100%]
52 passed, 20 warnings in 7.27s
```

The warnings are the two `StarletteDeprecationWarning`s the starter README says to expect.

## Real time spent

About 6.5 hours of hands-on work, spread over 21 to 24 Dec around an eye infection and a university exam on 23 Dec. That includes reading and understanding every block before committing it.

| Part | Time |
|---|---|
| Reading the brief and starter pack, setup (Python 3.12, venv, pyenv issue) | 1 h |
| Part 1: wrapper and tests | 1.5 h |
| Part 2: investigation of the ticket and logs | 45 min |
| Part 3: service fix, regression tests, before and after runs | 1 h |
| Part 4: timeouts, retries, circuit breaker | 1 h |
| Documents (RCA, customer reply, API, AI use, stuck log, README) | 1.25 h |
| **Total** | **about 6.5 h** |

## What is left

- `wrapper/app.py` and `service/app.py` repeat the provider-reply parsing. With more time I would move it to one shared module in `common/`.
- In-memory state: charges, submission ids and the breaker would move to a database with a unique key on (org, submission id), and the breaker would be shared across processes.
- Alerting from the RCA: on unreadable provider replies, and a daily check that charges equal successful responses.
- The timeout is tested with `httpx.MockTransport`, as the brief suggests. I did not add a test against a real server in a thread. The `curl` above with `/_mode/slow` shows it by hand.
- If an unexpected exception happens inside the wrapper, FastAPI still returns its plain 500 page. A catch-all handler that returns the envelope would close that gap.
