# RCA: Ticket #5823, Sorrel Capital overnight batch failures and overcharges

## Summary

Sorrel Capital's overnight batch failed partly on 26 and 27 Nov and was charged for checks that failed. Our API was not down for maintenance. Three bugs in `service/app.py` (v2.9.4) met a change in the provider's LLP response format and two short provider outages. 43 checks across two customers were charged wrongly, INR 258 in total.

## Timeline

Times as in `support/service.log`.

| When | What | Evidence |
|---|---|---|
| 25 Nov 18:32 | Service v2.9.4 starts | line 1 |
| 26 Nov 00:50 to 03:27 | Sorrel batch: 16 businesses, 28 calls | lines 2 to 103 |
| 26 Nov 02:04 to 02:14 | Provider returns 503 HTML. SRL-7323 and SRL-7326 fail on all 5 attempts (first call plus 4 retries 1 s apart). Not charged | lines 30 to 59 |
| 26 Nov 02:34 | SRL-7332 gets `FAILED` E214 on all 5 attempts and is charged 5 times | lines 64 to 83 |
| 26 Nov 14:59 | Last LLP answer in the old CamelCase format (BFL-243), handled fine | line 125 |
| 27 Nov 00:54 to 03:47 | Sorrel batch: 18 businesses, 54 calls | lines 128 to 483 |
| 27 Nov 01:03 | First LLP answer in the new snake_case format (SRL-7424). `KeyError: 'EntityName'`, HTTP 500, charge booked before the error. Repeats for all 6 LLPs in the batch, 5 attempts each | lines 132 to 176 |
| 27 Nov 02:02 to 02:13 | Provider 503 again. SRL-7442 and SRL-7445 fail on all attempts. Not charged | lines 279 to 308 |
| 27 Nov 02:35 | SRL-7451 (same business as SRL-7332) gets E214 5 times, charged 5 times | lines 354 to 373 |
| 27 Nov 11:02 and 13:52 | Same crash in daytime for Brightferry (BFL-245, BFL-248). BFL-247 E214 charged | lines 488, 501, 505 |
| 28 Nov 11:40 | Ticket #5823 received | `support/ticket.md` |

## Impact

| Customer, night | Businesses | Calls | Failed businesses | Charges | Correct charges | Wrongly charged |
|---|---|---|---|---|---|---|
| Sorrel, 26 Nov | 16 | 28 | 3 | 18 | 13 | 5 (INR 30) |
| Sorrel, 27 Nov | 18 | 54 | 9 | 44 | 9 | 35 (INR 210) |
| Brightferry, 27 Nov | 7 | 7 | 3 | 7 | 4 | 3 (INR 18) |
| **Total** | | | **15** | | | **43 (INR 258)** |

"Correct charges" are found companies plus NO_MATCH (SRL-7311, SRL-7466), which are billable. The ticket's "44 charged checks for 18 businesses" matches the log exactly. Brightferry has not reported anything yet.

## Root causes

**1. The provider changed its LLP response format, and we indexed fields directly.**
Before 26 Nov 14:59, LLPs came as `EntityName` / `IncorpDate: "17/03/2017"` (line 7). From 27 Nov 01:03 they came as `entity_name` / `incorp_date: "2017-03-17"` (line 133). `service/app.py` line 63 reads `entity["EntityName"]`, which raised `KeyError` (lines 135 to 139) and returned HTTP 500. This hit every LLP check: 6 Sorrel businesses and 2 Brightferry checks. The provider docs we have still only show the CamelCase format.

**2. Charges were booked for failures.**
`book_charge` is called in a `finally` block (`service/app.py` lines 67 to 68), so it runs even when the response raises. Line 134 shows `charge_booked` written before the 500 on line 140. Separately, a provider `FAILED` answer returned `source_fault(billed=True)` (line 54), so E214 results were charged (lines 65 to 66).

**3. `X-Submission-Id` was logged but never used.**
Every retry made a new provider lookup and a new charge. SRL-7424 shows 5 requests and 5 charges in 7 seconds (lines 132 to 176). That turned each failed business into 5 charges.

**Contributing: provider outages around 02:00 to 02:15 on both nights.**
The provider returned 503 HTML for about 10 minutes each night. These calls were not charged. Retries 1 s apart cannot ride out a 10 minute outage, so the customer saw it as "down at night".

**Contributing: personal data in our logs.**
Lines 43 to 48 log the full registration number, the director name and the provider's raw response body for every request. This was not part of the ticket, but it breaks our logging rule and is fixed in the same change.

## Fix

Commit `7ee6879`, in `service/app.py`:

- Accept both provider formats. `/screen` still returns `incorporated_on` as `DD/MM/YYYY`.
- Charge only when the customer gets a result (found or NO_MATCH), after the response is built. Any unexpected provider reply becomes a 502 with no charge, never a 500.
- Replay by (`X-Org-Id`, `X-Submission-Id`): a repeat of a successful check returns the stored result with `billed: false`. The same id with a different body is a 409. Errors are not stored, so a retry after an error is a fresh attempt.
- Send a hashed `X-Call-Id` to the provider so our own retries are not billed twice by the provider.
- Logs carry a masked registration number only. No director name, no raw provider body.
- Normalise the number once (trim, uppercase). Bad input gets the 400 `MALFORMED_REQUEST` envelope. Throttling is a 429.

`tests/test_service_regression.py` covers each root cause. 9 of its 10 tests fail on the original code on a behaviour assertion and all 10 pass on the fix. The 10th guards the unchanged `/charge-log` shape. Runs are in the README.

## Stopping it recurring

- **Credit customers:** Sorrel INR 240 for 40 checks, Brightferry INR 18 for 3 checks.
- **Alert on provider shape changes:** count `REGISTRY_FAILURE` from unreadable replies and alert above a small rate, instead of finding out from a customer.
- **Reconcile billing daily:** charges should equal successful responses, and no submission id should be charged more than once.
- **Purge old logs** that hold full registration numbers, director names and raw bodies, per our retention policy.
- **Ask the provider** to announce format changes, and get the current schema in writing.
- **Move customers to `/v1/validate`**, which has per-attempt timeouts, a total budget and a retry policy that cannot double charge.
