"""Current production integration (v2): POST /screen, one charge per successful registry check."""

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

import httpx
from fastapi import FastAPI, Header, Request
from starlette.concurrency import run_in_threadpool

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = 6.00
REG_PATTERN = re.compile(r"[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}")
IN_FLIGHT_WAIT_SECONDS = 50.0

MESSAGES = {
    None: "Company found.",
    "NO_MATCH": "No company matches this registration number.",
    "MALFORMED_REQUEST": "The request is not valid.",
    "SUBMISSION_CONFLICT": "This submission id was already used with a different request.",
    "REGISTRY_THROTTLED": "The registry is busy. Please retry shortly.",
    "REGISTRY_FAILURE": "The registry lookup could not be completed.",
    "REGISTRY_TIMEOUT": "The registry did not answer in time.",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")

app = FastAPI(title="Registry check service v2")
http = httpx.Client(timeout=45)
LEDGER: list[dict] = []

LOCK = threading.Lock()
SUBMISSIONS: dict[tuple[str, str], "Submission"] = {}
CALL_GENERATION: dict[tuple[str, str], int] = {}


@dataclass
class Outcome:
    error_code: str | None
    message: str | None = None
    data: dict | None = None
    # True when the provider may have billed a DONE answer under this X-Call-Id.
    provider_may_have_billed: bool = False

    def __post_init__(self) -> None:
        if self.message is None:
            self.message = MESSAGES[self.error_code]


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
    # Normalise once, before anything else uses the number.
    reg = reg.strip().upper()
    if not REG_PATTERN.fullmatch(reg):
        return None
    director = body.get("director_name")
    if director is not None and not isinstance(director, str):
        return None
    fingerprint = json.dumps({**body, "registration_number": reg}, sort_keys=True)
    return reg, fingerprint


def pick(entity: dict, *keys: str) -> str | None:
    for key in keys:
        value = entity.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def to_ddmmyyyy(value: str | None) -> str | None:
    # /screen keeps its existing DD/MM/YYYY format, whichever format the provider sends.
    if value is None:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).strftime("%d/%m/%Y")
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
    # Root cause 1: since 27 Nov the provider sends LLPs as snake_case with an ISO date.
    # Accept both formats instead of indexing entity["EntityName"] directly.
    name = pick(entity, "EntityName", "entity_name")
    status = pick(entity, "EntityStatus", "entity_status")
    incorporated_on = to_ddmmyyyy(pick(entity, "IncorpDate", "incorp_date"))
    if not (name and status and incorporated_on):
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    return Outcome(None, data={"registration_number": reg, "entity_name": name,
                               "incorporated_on": incorporated_on, "entity_status": status})


def lookup(reg: str, call_id: str) -> Outcome:
    started = time.monotonic()
    try:
        resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": reg}, headers={"X-Call-Id": call_id})
    except httpx.HTTPError as exc:
        log.warning("source_error error=%s elapsed_ms=%d", type(exc).__name__, (time.monotonic() - started) * 1000)
        return Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    try:
        outcome = read_provider_reply(resp, reg)
    except Exception as exc:  # any surprise in the reply is a clean 502 with no charge, never a 500
        log.error("source_reply_unreadable error=%s", type(exc).__name__)
        outcome = Outcome("REGISTRY_FAILURE", provider_may_have_billed=True)
    # Root cause 4: never log the raw body, the full number or the director name.
    log.info("source_reply http=%s outcome=%s elapsed_ms=%d",
             resp.status_code, outcome.error_code or "FOUND", (time.monotonic() - started) * 1000)
    return outcome


def provider_call_id(org_id: str, submission_id: str, reg: str, generation: int) -> str:
    return hashlib.sha256(f"{org_id}\n{submission_id}\n{reg}\n{generation}".encode()).hexdigest()


def book_charge(org_id: str, submission_id: str | None) -> None:
    LEDGER.append({"org_id": org_id, "submission_id": submission_id, "amount": PRICE_PER_CHECK})
    log.info("charge_booked org=%s submission_id=%s amount=%.2f", org_id, submission_id, PRICE_PER_CHECK)


def respond(org_id: str, submission_id: str | None, reg: str, outcome: Outcome,
            entry: Submission | None = None):
    # Root cause 2: charge only when the customer got an answer (found or no match),
    # never in a finally block and never for a provider failure.
    billed = outcome.error_code in SUCCESS_CODES
    with LOCK:
        if billed:
            book_charge(org_id, submission_id)
            if entry is not None:
                entry.outcome = outcome
    log.info("screen org=%s submission_id=%s registration_number=%s outcome=%s billed=%s",
             org_id, submission_id, mask(reg), outcome.error_code or "FOUND", billed)
    return envelope(outcome.error_code, outcome.message, outcome.data, billed=billed)


def handle_screen(org_id: str | None, submission_id: str | None, raw: bytes):
    parsed = parse_body(raw)
    if org_id is None or parsed is None:
        log.info("screen org=%s submission_id=%s outcome=MALFORMED_REQUEST billed=False", org_id, submission_id)
        return envelope("MALFORMED_REQUEST", MESSAGES["MALFORMED_REQUEST"], billed=False)
    reg, fingerprint = parsed

    if submission_id is None:
        return respond(org_id, None, reg, lookup(reg, uuid.uuid4().hex))

    # Root cause 3: the customer's retries reuse the submission id, so a repeat of a
    # successful check is replayed instead of charged again.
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
                log.info("screen org=%s submission_id=%s outcome=SUBMISSION_CONFLICT billed=False",
                         org_id, submission_id)
                return envelope("SUBMISSION_CONFLICT", MESSAGES["SUBMISSION_CONFLICT"], billed=False)
            if entry.outcome is not None:
                log.info("screen org=%s submission_id=%s registration_number=%s outcome=REPLAY billed=False",
                         org_id, submission_id, mask(reg))
                done = entry.outcome
                return envelope(done.error_code, done.message, done.data, billed=False, replayed=True)
        if not entry.done.wait(IN_FLIGHT_WAIT_SECONDS):
            return envelope("REGISTRY_TIMEOUT", MESSAGES["REGISTRY_TIMEOUT"], billed=False)

    try:
        outcome = lookup(reg, call_id)
        if outcome.error_code not in SUCCESS_CODES and not outcome.provider_may_have_billed:
            with LOCK:
                CALL_GENERATION[key] = CALL_GENERATION.get(key, 0) + 1
        return respond(org_id, submission_id, reg, outcome, entry)
    finally:
        with LOCK:
            if entry.outcome is None:
                SUBMISSIONS.pop(key, None)
        entry.done.set()


@app.post("/screen")
async def check(request: Request):
    raw = await request.body()
    org_id = read_header(request, "x-org-id")
    submission_id = read_header(request, "x-submission-id")
    return await run_in_threadpool(handle_screen, org_id, submission_id, raw)


@app.get("/charge-log")
def charges(x_org_id: str = Header(...)):
    return [row for row in LEDGER if row["org_id"] == x_org_id]
