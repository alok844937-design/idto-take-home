"""Part 4: timeouts, retry policy and the circuit breaker.

Starlette's TestClient ignores timeouts, so these tests swap the wrapper's module-level `http` for an
httpx.Client on an httpx.MockTransport. Each handler records the calls it receives.
"""

import importlib

import httpx
import pytest

from tests.helpers import assert_envelope

URL = "/v1/validate"
HEADERS = {"X-Org-Id": "org_demo", "X-Submission-Id": "S-1"}
BODY = {"registration_number": "27BRKN2014PC481"}
FOUND_REPLY = {"state": "DONE", "entity": {"EntityName": "QUORVIN TEXTILES PRIVATE LIMITED",
                                           "IncorpDate": "17/03/2014", "EntityStatus": "LIVE"},
               "ref": "HCD-PC481", "source": "HaldenCorporateData"}


@pytest.fixture
def wrapper_app(wrapper, monkeypatch):
    module = importlib.import_module("wrapper.app")  # the copy the wrapper fixture just reloaded
    monkeypatch.setattr(module, "RETRY_BACKOFF_SECONDS", (0.0, 0.0))  # keep tests fast
    return module


def use_handler(monkeypatch, module, handler):
    calls = []

    def recording(request):
        calls.append(request)
        return handler(request, len(calls))

    monkeypatch.setattr(module, "http", httpx.Client(transport=httpx.MockTransport(recording)))
    return calls


def read_timeout(request):
    return request.extensions["timeout"]["read"]


def test_timeout_is_504_and_not_retried(wrapper, wrapper_app, monkeypatch):
    def handler(request, n):
        raise httpx.ReadTimeout("timed out", request=request)

    calls = use_handler(monkeypatch, wrapper_app, handler)
    response = wrapper.post(URL, json=BODY, headers=HEADERS)
    assert_envelope(response, http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert len(calls) == 1  # the provider may have billed it, so no retry
    assert wrapper.get("/v1/billing", headers=HEADERS).json()["charges"] == []


def test_each_attempt_gets_a_3_5_second_timeout(wrapper, wrapper_app, monkeypatch):
    calls = use_handler(monkeypatch, wrapper_app, lambda request, n: httpx.Response(200, json=FOUND_REPLY))
    assert_envelope(wrapper.post(URL, json=BODY, headers=HEADERS), http_status=200, error_code=None, billed=True)
    assert read_timeout(calls[0]) == 3.5


def test_5xx_is_retried_with_the_same_call_id(wrapper, wrapper_app, monkeypatch):
    def handler(request, n):
        return httpx.Response(503, text="<html>down</html>") if n < 3 else httpx.Response(200, json=FOUND_REPLY)

    calls = use_handler(monkeypatch, wrapper_app, handler)
    response = wrapper.post(URL, json=BODY, headers=HEADERS)
    assert_envelope(response, http_status=200, error_code=None, billed=True)
    assert len(calls) == 3
    assert len({call.headers["X-Call-Id"] for call in calls}) == 1
    assert len(wrapper.get("/v1/billing", headers=HEADERS).json()["charges"]) == 1


def test_5xx_gives_up_after_three_attempts(wrapper, wrapper_app, monkeypatch):
    calls = use_handler(monkeypatch, wrapper_app, lambda request, n: httpx.Response(502, json={"error": "x"}))
    assert_envelope(wrapper.post(URL, json=BODY, headers=HEADERS), http_status=502,
                    error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == 3


def test_connect_error_is_retried(wrapper, wrapper_app, monkeypatch):
    def handler(request, n):
        if n == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=FOUND_REPLY)

    calls = use_handler(monkeypatch, wrapper_app, handler)
    assert_envelope(wrapper.post(URL, json=BODY, headers=HEADERS), http_status=200, error_code=None, billed=True)
    assert len(calls) == 2


def test_throttle_is_not_retried(wrapper, wrapper_app, monkeypatch):
    def handler(request, n):
        return httpx.Response(429, json={"state": "FAILED", "code": "E388", "note": "Too many requests"},
                              headers={"Retry-After": "3"})

    calls = use_handler(monkeypatch, wrapper_app, handler)
    assert_envelope(wrapper.post(URL, json=BODY, headers=HEADERS), http_status=429,
                    error_code="REGISTRY_THROTTLED", billed=False)
    assert len(calls) == 1  # the provider bills every throttled request


def test_attempts_stay_inside_the_total_budget(wrapper, wrapper_app, monkeypatch):
    monkeypatch.setattr(wrapper_app, "TOTAL_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(wrapper_app, "RETRY_BACKOFF_SECONDS", (0.6, 0.6))
    calls = use_handler(monkeypatch, wrapper_app, lambda request, n: httpx.Response(503, text="down"))
    assert_envelope(wrapper.post(URL, json=BODY, headers=HEADERS), http_status=502,
                    error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == 2  # a third attempt would start after the budget is spent
    assert 0.9 < read_timeout(calls[0]) <= 1.0  # never longer than what is left of the budget
    assert read_timeout(calls[1]) < 0.5


def test_breaker_fails_fast_and_recovers(wrapper, wrapper_app, monkeypatch):
    healthy = {"value": False}

    def handler(request, n):
        if healthy["value"]:
            return httpx.Response(200, json=FOUND_REPLY)
        return httpx.Response(503, text="down")

    calls = use_handler(monkeypatch, wrapper_app, handler)
    for submission_id in ("S-1", "S-2"):  # 3 attempts, then 2 more before the breaker opens
        response = wrapper.post(URL, json=BODY, headers={"X-Org-Id": "org_demo", "X-Submission-Id": submission_id})
        assert_envelope(response, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == 5

    response = wrapper.post(URL, json=BODY, headers={"X-Org-Id": "org_demo", "X-Submission-Id": "S-3"})
    assert_envelope(response, http_status=503, error_code="REGISTRY_DOWN", billed=False)
    assert len(calls) == 5  # failed fast, no provider call

    monkeypatch.setattr(wrapper_app.BREAKER, "cooldown_seconds", 0.0)
    healthy["value"] = True
    response = wrapper.post(URL, json=BODY, headers={"X-Org-Id": "org_demo", "X-Submission-Id": "S-3"})
    assert_envelope(response, http_status=200, error_code=None, billed=True)
