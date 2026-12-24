# Registry validation API

Validate an Indian business registration number and get the company's name, incorporation date and status.

Base URL in this repo: `http://127.0.0.1:8001`

## POST /v1/validate

### Headers

| Header | Required | Meaning |
|---|---|---|
| `X-Org-Id` | yes | Your organisation id. |
| `X-Submission-Id` | no, but recommended | Your id for this check. Send the same id when you retry, and you will never be charged twice. Ids are scoped to your organisation. |
| `Content-Type` | yes | `application/json` |

### Body

```json
{"registration_number": "27BRKN2014PC481", "purpose": "vendor onboarding"}
```

- `registration_number` (string, required): 15 characters. 2 digit state code, 4 letter name block, 4 digit year, 2 letter entity type, 3 digit serial. We trim spaces and uppercase it before checking.
- `purpose` (string, optional): free text for your own records. We do not send it anywhere and do not return it.

### Responses

Every response has the same shape:

| Field | Meaning |
|---|---|
| `status` | `success` or `error` |
| `error_code` | `null` when a company was found, otherwise a code from the table below |
| `message` | Human-readable summary |
| `data` | The company on success, otherwise `null` |
| `billed` | `true` if this request was charged |
| `replayed` | Only present, and `true`, when we returned a stored result for a repeated `X-Submission-Id` |

Company found (HTTP 200):

```json
{"status": "success", "error_code": null, "message": "Company found.",
 "data": {"registration_number_masked": "27**********481",
          "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
          "incorporated_on": "2014-03-17", "entity_status": "LIVE"},
 "billed": true}
```

Same `X-Submission-Id` and body sent again (HTTP 200, not charged):

```json
{"status": "success", "error_code": null, "message": "Company found.",
 "data": {"registration_number_masked": "27**********481",
          "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
          "incorporated_on": "2014-03-17", "entity_status": "LIVE"},
 "billed": false, "replayed": true}
```

Error (HTTP 502):

```json
{"status": "error", "error_code": "REGISTRY_FAILURE",
 "message": "The registry lookup could not be completed.", "data": null, "billed": false}
```

### Error codes

| `error_code` | HTTP | Billed | What it means | Should you retry? |
|---|---|---|---|---|
| `null` | 200 | yes | Company found | No |
| `NO_MATCH` | 200 | yes | The number is well formed, but no company has it | No |
| `MALFORMED_REQUEST` | 400 | no | Missing `X-Org-Id`, bad or missing body, number fails our format check, or the registry rejected the number | No. Fix the request first |
| `SUBMISSION_CONFLICT` | 409 | no | This `X-Submission-Id` was already used with a different body | No. Use a new submission id |
| `REGISTRY_THROTTLED` | 429 | no | The registry is busy | Yes, after a few seconds |
| `REGISTRY_FAILURE` | 502 | no | The registry returned an error or an unusable answer | Yes, with backoff |
| `REGISTRY_DOWN` | 503 | no | The registry is down, and we failed fast without calling it | Yes, after about 30 seconds |
| `REGISTRY_TIMEOUT` | 504 | no | The registry did not answer within our time budget | Yes, with the same `X-Submission-Id` |

## Billing

A check costs INR 6.00. You are charged only when `billed` is `true`: when a company is found, or the answer is `NO_MATCH`. Errors are never charged. A repeat of a successful check with the same `X-Submission-Id` and body returns the stored result with `billed: false`. A repeat after an error is a fresh attempt.

If you send the same `X-Submission-Id` while the first request is still running, the second request waits for the first and gets its result as a replay. You are charged once.

## Retries

**On our side.** Each call to the registry gets up to 3.5 seconds, and the whole request has a budget of 11 seconds. When the registry returns a 5xx or cannot be reached, we retry up to twice inside that budget. We do not retry throttling or timeouts, so that a check is never paid for twice. When the registry keeps failing, we stop calling it for 30 seconds and answer `REGISTRY_DOWN` straight away.

**On your side.**
- Always send an `X-Submission-Id`, and reuse it on every retry of the same check.
- Retry only 429, 502, 503 and 504.
- Back off between retries, for example 1, 5 and 15 minutes in a batch, or retry failed items at the end of the batch. Retries a second apart will not get past a short registry outage.

## GET /v1/billing

Your charges. Header `X-Org-Id` is required. Without it you get the 400 `MALFORMED_REQUEST` envelope.

```json
{"org_id": "org_demo", "currency": "INR", "total": "12.00",
 "charges": [{"submission_id": "s-1", "error_code": null, "amount": "6.00"},
             {"submission_id": null, "error_code": "NO_MATCH", "amount": "6.00"}]}
```

Money values are strings with two decimals.
