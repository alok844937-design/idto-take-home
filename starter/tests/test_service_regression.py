"""Regression tests for ticket #5823.

Every test except the last fails on the original service/app.py on a behaviour assertion and passes on
the fix. The last one guards the /charge-log shape, which must not change.
"""

import logging

from tests.helpers import assert_envelope

URL = "/screen"
FOUND = "27BRKN2014PC481"
LLP = "33DNBR2017LL219"
REGISTER_ERROR = "24VRDL2019PC777"


def screen(service, body, org="org_sorrel", submission_id=None):
    headers = {}
    if org is not None:
        headers["X-Org-Id"] = org
    if submission_id is not None:
        headers["X-Submission-Id"] = submission_id
    return service.post(URL, json=body, headers=headers)


def charge_log(service, org="org_sorrel"):
    return service.get("/charge-log", headers={"X-Org-Id": org}).json()


# Root cause 1: the provider sends LLPs as snake_case with an ISO date, and the service crashed with KeyError.
def test_llp_lookup_returns_company_not_500(service):
    response = screen(service, {"registration_number": LLP}, submission_id="SRL-7430")
    body = assert_envelope(response, http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number": LLP, "entity_name": "QUORVIN TEXTILES LLP",
                            "incorporated_on": "17/03/2017", "entity_status": "LIVE"}


# Root cause 2: the charge was booked in a finally block, so failed checks were charged.
def test_failed_lookup_is_not_charged(service):
    response = screen(service, {"registration_number": REGISTER_ERROR}, submission_id="SRL-7451")
    assert_envelope(response, http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert charge_log(service) == []


def test_batch_retries_of_an_llp_check_are_charged_once(service):
    # Ticket: SRL-7430 was sent 5 times (first call plus 4 retries) and charged 5 times, all 500s.
    responses = [screen(service, {"registration_number": LLP}, submission_id="SRL-7430") for _ in range(5)]
    assert_envelope(responses[0], http_status=200, error_code=None, billed=True)
    for response in responses[1:]:
        assert_envelope(response, http_status=200, error_code=None, billed=False, replayed=True)
    assert len(charge_log(service)) == 1


# Root cause 3: retries with the same submission id were each charged again.
def test_retry_with_same_submission_id_is_charged_once(service):
    first = screen(service, {"registration_number": FOUND}, submission_id="SRL-7421")
    assert_envelope(first, http_status=200, error_code=None, billed=True)
    again = screen(service, {"registration_number": FOUND}, submission_id="SRL-7421")
    assert_envelope(again, http_status=200, error_code=None, billed=False, replayed=True)
    assert len(charge_log(service)) == 1


def test_same_submission_id_with_different_body_is_a_conflict(service):
    screen(service, {"registration_number": FOUND}, submission_id="SRL-7421")
    response = screen(service, {"registration_number": LLP}, submission_id="SRL-7421")
    assert_envelope(response, http_status=409, error_code="SUBMISSION_CONFLICT", billed=False)
    assert len(charge_log(service)) == 1


# Root cause 4: the service logged full registration numbers, director names and the provider's raw body.
def test_logs_have_no_personal_data(service, caplog):
    caplog.set_level(logging.INFO)
    screen(service, {"registration_number": FOUND, "director_name": "TEST DIRECTOR"}, submission_id="SRL-1")
    assert "27**********481" in caplog.text  # we still log the check, but masked
    for secret in (FOUND, "TEST DIRECTOR", "QUORVIN", "HaldenCorporateData"):
        assert secret not in caplog.text


# Part 1 rules that also apply to /screen.
def test_number_is_normalised_and_echoed(service):
    response = screen(service, {"registration_number": "  27brkn2014pc481 "})
    body = assert_envelope(response, http_status=200, error_code=None, billed=True)
    assert body["data"]["registration_number"] == FOUND


def test_bad_input_gets_400_envelope_and_no_charge(service):
    assert_envelope(screen(service, {"registration_number": "27BRKN"}), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)
    assert_envelope(screen(service, {"registration_number": FOUND}, org=None), http_status=400,
                    error_code="MALFORMED_REQUEST", billed=False)
    assert charge_log(service) == []


def test_throttled_is_429_and_not_charged(service, provider):
    provider.post("/_mode/ratelimit")
    assert_envelope(screen(service, {"registration_number": FOUND}), http_status=429,
                    error_code="REGISTRY_THROTTLED", billed=False)
    assert charge_log(service) == []


def test_charge_log_shape_is_unchanged(service):
    screen(service, {"registration_number": FOUND}, submission_id="SRL-1")
    assert charge_log(service) == [{"org_id": "org_sorrel", "submission_id": "SRL-1", "amount": 6.0}]
