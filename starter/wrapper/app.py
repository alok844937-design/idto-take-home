"""idto registry wrapper: POST /v1/validate and GET /v1/billing in front of the registry provider."""

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE = Decimal("6.00")
CURRENCY = "INR"
REG_PATTERN = re.compile(r"[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}")
IN_FLIGHT_WAIT_SECONDS = 15.0

# Part 4: reliability settings.
ATTEMPT_TIMEOUT_SECONDS = 3.5
TOTAL_BUDGET_SECONDS = 11.0
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (0.2, 0.5)  # pause before attempt 2 and attempt 3
BREAKER_THRESHOLD = 5  # consecutive unhealthy attempts before we stop calling the provider
BREAKER_COOLDOWN_SECONDS = 30.0

MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "The request is not valid.",
    "SUBMISSION_CONFLICT": "This submission id was already used with a different request.",
    "REGISTRY_THROTTLED": "The registry is busy. Please retry shortly.",
    "REGISTRY_FAILURE": "The registry lookup could not be completed.",
    "REGISTRY_TIMEOUT": "The registry did not answer in time.",
    "REGISTRY_DOWN": "The registry is unavailable right now.",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("wrapper")

app = FastAPI(title="idto registry validation API")
http = httpx.Client(timeout=ATTEMPT_TIMEOUT_SECONDS)

LOCK = threading.Lock()
CHARGES: list[dict] = []
SUBMISSIONS: dict[tuple[str, str], "Submission"] = {}
CALL_GENERATION: dict[tuple[str, str], int] = {}


@dataclass
class Outcome:
    error_code: str | None
    message: str | None = None
    data: dict | None = None
    # True when the provider may have billed a DONE answer under this X-Call-Id
    # (we got a 200 we could not use, or the call broke off). Then a fresh attempt
    # must reuse the same X-Call-Id so the provider returns the stored answer for free.
    provider_may_have_billed: bool = False

    def __post_init__(self) -> None:
        if self.message is None:
            self.message = MESSAGES[self.error_code]


class CircuitBreaker:
    """Opens after BREAKER_THRESHOLD unhealthy attempts in a row, so customers fail fast while the provider is down.

    After the cooldown it lets calls through again. One more unhealthy attempt opens it straight away;
    a healthy one closes it.
    """

    def __init__(self, threshold: int, cooldown_seconds: float) -> None:
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self.failures = 0
        self.opened_at: float | None = None
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.opened_at is None:
                return True
            if time.monotonic() - self.opened_at >= self.cooldown_seconds:
                self.opened_at = None
                self.failures = self.threshold - 1
                return True
            return False

    def record(self, healthy: bool) -> None:
        with self.lock:
            if healthy:
                self.failures = 0
                self.opened_at = None
                return
            self.failures += 1
            if self.failures >= self.threshold:
                self.opened_at = time.monotonic()


BREAKER = CircuitBreaker(BREAKER_THRESHOLD, BREAKER_COOLDOWN_SECONDS)


@dataclass
class Submission:
    fingerprint: str
    outcome: Outcome | None = None
    done: threading.Event = field(default_factory=threading.Event)


def mask(reg: str) -> str:
    return reg[:2] + "*" * 10 + reg[-3:]


def read_header(request: Request, name: str) -> str | None:
    value = request.headers.get(name)
    if value is None or not value.strip():
        return None
    return value


def parse_body(raw: bytes) -> tuple[str, str] | None:
    """Return (normalised registration number, request fingerprint), or None if the body is invalid."""
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    reg = body.get("registration_number")
    if not isinstance(reg, str):
        return None
    reg = reg.strip().upper()
    if not REG_PATTERN.fullmatch(reg):
        return None
    purpose = body.get("purpose")
    if purpose is not None and not isinstance(purpose, str):
        return None
    fingerprint = json.dumps({**body, "registration_number": reg}, sort_keys=True)
    return reg, fingerprint


def pick(entity: dict, *keys: str) -> str | None:
    for key in keys:
        value = entity.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def to_iso_date(value: str | None) -> str | None:
    if value is None:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def read_provider_reply(resp: httpx.Response, reg: str) -> Outcome:
    if resp.status_code == 429:
        return Outcome("REGISTRY_THROTTLED")
    if resp.status_code != 200:
        return Outcome("REGISTRY_FAILURE")
    try:
        body = resp.json()
    except ValueError:
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    if not isinstance(body, dict):
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    state = body.get("state")
    if state == "FAILED":
        code = body.get("code")
        if code == "E117":
            return Outcome("MALFORMED_REQUEST", "The registry rejected this registration number.")
        if code == "E388":
            return Outcome("REGISTRY_THROTTLED")
        return Outcome("REGISTRY_FAILURE")
    if state != "DONE" or "entity" not in body:
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    entity = body["entity"]
    if entity is None:
        return Outcome("NO_MATCH")
    if not isinstance(entity, dict):
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    # The provider sends LLPs as snake_case with an ISO date, and companies as
    # CamelCase with DD/MM/YYYY. Accept both.
    name = pick(entity, "EntityName", "entity_name")
    status = pick(entity, "EntityStatus", "entity_status")
    incorporated_on = to_iso_date(pick(entity, "IncorpDate", "incorp_date"))
    if not (name and status and incorporated_on):
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    return Outcome(None, data={
        "registration_number_masked": mask(reg),
        "entity_name": name,
        "incorporated_on": incorporated_on,
        "entity_status": status,
    })


def attempt_once(reg: str, call_id: str, timeout: float) -> tuple[Outcome, bool]:
    """One provider call. Returns (outcome, safe_to_retry)."""
    started = time.monotonic()
    try:
        resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": reg},
                         headers={"X-Call-Id": call_id}, timeout=timeout)
    except httpx.TimeoutException as exc:
        # The provider may have served (and billed) a DONE answer we never received. Retrying here could
        # make it bill us twice, so we give up and let the customer retry with the same submission id.
        BREAKER.record(healthy=False)
        log.warning("provider_call error=%s elapsed_ms=%d", type(exc).__name__, (time.monotonic() - started) * 1000)
        return Outcome("REGISTRY_TIMEOUT", provider_may_have_billed=True), False
    except httpx.ConnectError as exc:
        # The request never reached the provider, so nothing was billed: safe to retry.
        BREAKER.record(healthy=False)
        log.warning("provider_call error=%s elapsed_ms=%d", type(exc).__name__, (time.monotonic() - started) * 1000)
        return Outcome("REGISTRY_FAILURE"), True
    except httpx.HTTPError as exc:
        BREAKER.record(healthy=False)
        log.warning("provider_call error=%s elapsed_ms=%d", type(exc).__name__, (time.monotonic() - started) * 1000)
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True), False
    BREAKER.record(healthy=resp.status_code < 500)
    outcome = read_provider_reply(resp, reg)
    log.info("provider_call http=%s outcome=%s elapsed_ms=%d",
             resp.status_code, outcome.error_code or "FOUND", (time.monotonic() - started) * 1000)
    # Only a 5xx is retried: the provider did not answer, so it billed nothing. A 429 is billed by the
    # provider, a timeout may have been billed, and every other answer will not change on a retry.
    return outcome, resp.status_code >= 500


def lookup(reg: str, call_id: str) -> Outcome:
    """Call the provider with retries, inside the total budget. Every attempt reuses the same X-Call-Id."""
    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    outcome: Outcome | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if not BREAKER.allow():
            log.warning("provider_call skipped reason=breaker_open attempt=%d", attempt)
            return outcome or Outcome("REGISTRY_DOWN")
        remaining = deadline - time.monotonic()
        outcome, retry = attempt_once(reg, call_id, min(ATTEMPT_TIMEOUT_SECONDS, remaining))
        if not retry or attempt == MAX_ATTEMPTS:
            break
        pause = RETRY_BACKOFF_SECONDS[attempt - 1]
        if time.monotonic() + pause >= deadline:
            break
        time.sleep(pause)
    return outcome


def provider_call_id(org_id: str, submission_id: str, reg: str, generation: int) -> str:
    # Provider keys are shared across all our customers, so the org id must be part of the key.
    # Hashing keeps customer ids out of what we send to the provider.
    return hashlib.sha256(f"{org_id}\n{submission_id}\n{reg}\n{generation}".encode()).hexdigest()


def respond(org_id: str, submission_id: str | None, reg: str, outcome: Outcome,
            entry: Submission | None = None):
    billed = outcome.error_code in SUCCESS_CODES
    with LOCK:
        if billed:
            CHARGES.append({"org_id": org_id, "submission_id": submission_id,
                            "error_code": outcome.error_code, "amount": PRICE})
            if entry is not None:
                entry.outcome = outcome
    log.info("validate org=%s submission_id=%s registration_number=%s outcome=%s billed=%s",
             org_id, submission_id, mask(reg), outcome.error_code or "FOUND", billed)
    return envelope(outcome.error_code, outcome.message, outcome.data, billed=billed)


def handle_validate(org_id: str | None, submission_id: str | None, raw: bytes):
    # Request validation runs before any submission id lookup or provider call.
    parsed = parse_body(raw)
    if org_id is None or parsed is None:
        log.info("validate org=%s submission_id=%s outcome=MALFORMED_REQUEST billed=False", org_id, submission_id)
        return envelope("MALFORMED_REQUEST", MESSAGES["MALFORMED_REQUEST"], billed=False)
    reg, fingerprint = parsed

    if submission_id is None:
        return respond(org_id, None, reg, lookup(reg, uuid.uuid4().hex))

    key = (org_id, submission_id)
    while True:
        with LOCK:
            entry = SUBMISSIONS.get(key)
            if entry is None:
                entry = Submission(fingerprint)
                SUBMISSIONS[key] = entry
                call_id = provider_call_id(org_id, submission_id, reg, CALL_GENERATION.get(key, 0))
                break
            if entry.fingerprint != fingerprint:
                log.info("validate org=%s submission_id=%s outcome=SUBMISSION_CONFLICT billed=False",
                         org_id, submission_id)
                return envelope("SUBMISSION_CONFLICT", MESSAGES["SUBMISSION_CONFLICT"], billed=False)
            if entry.outcome is not None:
                log.info("validate org=%s submission_id=%s registration_number=%s outcome=REPLAY billed=False",
                         org_id, submission_id, mask(reg))
                done = entry.outcome
                return envelope(done.error_code, done.message, done.data, billed=False, replayed=True)
        # Same submission id is still in flight: wait for it, then loop to replay or retry.
        if not entry.done.wait(IN_FLIGHT_WAIT_SECONDS):
            return envelope("REGISTRY_TIMEOUT", MESSAGES["REGISTRY_TIMEOUT"], billed=False)

    try:
        outcome = lookup(reg, call_id)
        if outcome.error_code not in SUCCESS_CODES and not outcome.provider_may_have_billed:
            # Nothing billable is stored under this key, so the next attempt gets a fresh one.
            # Otherwise a cached FAILED answer would block every later retry.
            with LOCK:
                CALL_GENERATION[key] = CALL_GENERATION.get(key, 0) + 1
        return respond(org_id, submission_id, reg, outcome, entry)
    finally:
        with LOCK:
            if entry.outcome is None:
                # Errors are not remembered: the next request with this id is a fresh attempt.
                SUBMISSIONS.pop(key, None)
        entry.done.set()


@app.exception_handler(StarletteHTTPException)
async def envelope_http_errors(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/v1/"):
        return envelope("MALFORMED_REQUEST", MESSAGES["MALFORMED_REQUEST"], billed=False)
    return await http_exception_handler(request, exc)


@app.post("/v1/validate")
async def validate(request: Request):
    raw = await request.body()
    org_id = read_header(request, "x-org-id")
    submission_id = read_header(request, "x-submission-id")
    return await run_in_threadpool(handle_validate, org_id, submission_id, raw)


@app.get("/v1/billing")
def billing(request: Request):
    org_id = read_header(request, "x-org-id")
    if org_id is None:
        return envelope("MALFORMED_REQUEST", MESSAGES["MALFORMED_REQUEST"], billed=False)
    with LOCK:
        rows = [row for row in CHARGES if row["org_id"] == org_id]
    total = sum((row["amount"] for row in rows), Decimal("0.00"))
    return {
        "org_id": org_id,
        "currency": CURRENCY,
        "total": f"{total:.2f}",
        "charges": [{"submission_id": row["submission_id"], "error_code": row["error_code"],
                     "amount": f"{row['amount']:.2f}"} for row in rows],
    }
