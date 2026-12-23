import logging
import threading

import pytest

from provider import mock_provider
from tests.helpers import assert_envelope

URL = "/v1/validate"
FOUND = "27BRKN2014PC481"
LLP = "33DNBR2017LL219"
NO_MATCH = "33TNBY2011PC310"
REGISTER_ERROR = "24VRDL2019PC777"
PROVIDER_REJECTS = "00ABCD2014PC123"


def post(wrapper, body, org="org_demo", submission_id=None):
    headers = {}
    if org is not None:
        headers["X-Org-Id"] = org
    if submission_id is not None:
        headers["X-Submission-Id"] = submission_id
    return wrapper.post(URL, json=body, headers=headers)


def billing(wrapper, org="org_demo"):
    return wrapper.get("/v1/billing", headers={"X-Org-Id": org}).json()


def provider_billed():
    return mock_provider.state["billable_calls"]


def test_company_found(wrapper):
    response = post(wrapper, {"registration_number": FOUND, "purpose": "vendor onboarding"})
    body = assert_envelope(response, http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number_masked": "27**********481",
                            "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
                            "incorporated_on": "2014-03-17", "entity_status": "LIVE"}
    assert "vendor onboarding" not in response.text
    assert billing(wrapper) == {"org_id": "org_demo", "currency": "INR", "total": "6.00",
                                "charges": [{"submission_id": None, "error_code": None, "amount": "6.00"}]}


def test_llp_in_snake_case_format(wrapper):
    body = assert_envelope(post(wrapper, {"registration_number": LLP}), http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number_masked": "33**********219",
                            "entity_name": "QUORVIN TEXTILES LLP",
                            "incorporated_on": "2017-03-17", "entity_status": "LIVE"}


def test_input_is_trimmed_and_uppercased(wrapper):
    response = post(wrapper, {"registration_number": "  27brkn2014pc481 "})
    assert_envelope(response, http_status=200, error_code=None, billed=True)


def test_no_match_is_billed(wrapper):
    assert_envelope(post(wrapper, {"registration_number": NO_MATCH}), http_status=200, error_code="NO_MATCH",
                    billed=True)
    assert billing(wrapper)["charges"] == [{"submission_id": None, "error_code": "NO_MATCH", "amount": "6.00"}]


@pytest.mark.parametrize("reg", ["27BRKN2014PC48", "27BRKN2014PC4811", "ABCDEFGHIJKLMNO", "27BRK12014PC481"])
def test_input_check_fails_before_provider_call(wrapper, provider, reg):
    provider.post("/_mode/outage")  # if we called the provider, we would get 502, not 400
    assert_envelope(post(wrapper, {"registration_number": reg}), http_status=400, error_code="MALFORMED_REQUEST",
                    billed=False)
    assert billing(wrapper)["charges"] == []


def test_missing_org_header(wrapper):
    assert_envelope(post(wrapper, {"registration_number": FOUND}, org=None), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)


@pytest.mark.parametrize("content", [b"", b"not json", b"[1, 2]", b'{"purpose": "x"}',
                                     b'{"registration_number": 27}',
                                     b'{"registration_number": "27BRKN2014PC481", "purpose": 5}'])
def test_missing_or_bad_body(wrapper, content):
    response = wrapper.post(URL, content=content,
                            headers={"X-Org-Id": "org_demo", "Content-Type": "application/json"})
    assert_envelope(response, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_provider_rejects_number(wrapper):
    assert_envelope(post(wrapper, {"registration_number": PROVIDER_REJECTS}), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)


def test_same_submission_is_replayed_and_not_charged_again(wrapper):
    first = post(wrapper, {"registration_number": FOUND}, submission_id="S-1")
    first_body = assert_envelope(first, http_status=200, error_code=None, billed=True)
    again = post(wrapper, {"registration_number": " 27brkn2014pc481"}, submission_id="S-1")
    again_body = assert_envelope(again, http_status=200, error_code=None, billed=False, replayed=True)
    assert again_body["data"] == first_body["data"]
    assert billing(wrapper)["total"] == "6.00"
    assert provider_billed() == 1


def test_no_match_is_replayed(wrapper):
    post(wrapper, {"registration_number": NO_MATCH}, submission_id="S-1")
    again = post(wrapper, {"registration_number": NO_MATCH}, submission_id="S-1")
    assert_envelope(again, http_status=200, error_code="NO_MATCH", billed=False, replayed=True)
    assert len(billing(wrapper)["charges"]) == 1


@pytest.mark.parametrize("second_body", [{"registration_number": LLP},
                                         {"registration_number": FOUND, "purpose": "other"}])
def test_submission_conflict(wrapper, second_body):
    post(wrapper, {"registration_number": FOUND}, submission_id="S-1")
    assert_envelope(post(wrapper, second_body, submission_id="S-1"), http_status=409,
                    error_code="SUBMISSION_CONFLICT", billed=False)
    assert len(billing(wrapper)["charges"]) == 1


def test_submission_ids_are_scoped_per_org(wrapper):
    a = post(wrapper, {"registration_number": FOUND}, org="org_a", submission_id="S-1")
    b = post(wrapper, {"registration_number": FOUND}, org="org_b", submission_id="S-1")
    assert_envelope(a, http_status=200, error_code=None, billed=True)
    assert_envelope(b, http_status=200, error_code=None, billed=True)
    assert len(billing(wrapper, "org_a")["charges"]) == 1
    assert len(billing(wrapper, "org_b")["charges"]) == 1


def test_errors_are_not_remembered(wrapper, provider):
    provider.post("/_mode/outage")
    assert_envelope(post(wrapper, {"registration_number": FOUND}, submission_id="S-2"), http_status=502,
                    error_code="REGISTRY_FAILURE", billed=False)
    provider.post("/_mode/normal")
    assert_envelope(post(wrapper, {"registration_number": FOUND}, submission_id="S-2"), http_status=200,
                    error_code=None, billed=True)


def test_validation_runs_before_submission_lookup(wrapper):
    post(wrapper, {"registration_number": FOUND}, submission_id="S-3")
    assert_envelope(post(wrapper, {"registration_number": "BAD"}, submission_id="S-3"), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)
    assert_envelope(post(wrapper, {"registration_number": FOUND}, org=None, submission_id="S-3"),
                    http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_throttled(wrapper, provider):
    provider.post("/_mode/ratelimit")
    assert_envelope(post(wrapper, {"registration_number": FOUND}), http_status=429,
                    error_code="REGISTRY_THROTTLED", billed=False)
    assert billing(wrapper)["charges"] == []


@pytest.mark.parametrize("mode,reg", [("normal", REGISTER_ERROR), ("outage", FOUND), ("malformed", FOUND)])
def test_registry_failure(wrapper, provider, mode, reg):
    provider.post(f"/_mode/{mode}")
    assert_envelope(post(wrapper, {"registration_number": reg}), http_status=502,
                    error_code="REGISTRY_FAILURE", billed=False)
    assert billing(wrapper)["charges"] == []


def test_billing_requires_org_header(wrapper):
    assert_envelope(wrapper.get("/v1/billing"), http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_billing_totals(wrapper):
    post(wrapper, {"registration_number": FOUND}, submission_id="s-1")
    post(wrapper, {"registration_number": NO_MATCH})
    assert billing(wrapper) == {"org_id": "org_demo", "currency": "INR", "total": "12.00",
                                "charges": [{"submission_id": "s-1", "error_code": None, "amount": "6.00"},
                                            {"submission_id": None, "error_code": "NO_MATCH", "amount": "6.00"}]}


def test_logs_have_no_personal_data(wrapper, caplog):
    caplog.set_level(logging.INFO)
    post(wrapper, {"registration_number": FOUND, "purpose": "vendor onboarding"}, submission_id="S-4")
    post(wrapper, {"registration_number": LLP})
    assert "27**********481" in caplog.text  # proves we do log, but masked
    for secret in (FOUND, LLP, "QUORVIN", "HaldenCorporateData", "vendor onboarding"):
        assert secret not in caplog.text


def test_in_flight_submission_waits_and_is_charged_once(wrapper, provider, monkeypatch):
    monkeypatch.setattr(mock_provider, "STALL_SECONDS", 0.5)
    provider.post("/_mode/slow")
    results = []

    def call():
        results.append(post(wrapper, {"registration_number": FOUND}, submission_id="S-9").json())

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    results.sort(key=lambda body: body.get("replayed", False))
    assert results[0]["billed"] is True and "replayed" not in results[0]
    assert results[1]["billed"] is False and results[1]["replayed"] is True
    assert len(billing(wrapper)["charges"]) == 1
    assert provider_billed() == 1
