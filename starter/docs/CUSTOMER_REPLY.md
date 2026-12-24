Subject: Ticket #5823: your overnight batch on 26 and 27 Nov

Hi,

Thanks for the detailed report and the examples.

Our API was not down for maintenance. Two things went wrong on our side. A change in how LLP records reach us made our service fail on those checks, and our billing charged you even when a check failed or was retried. On both nights the registry was also briefly unavailable, between about 02:00 and 02:15, which is why SRL-7442 failed.

What we have done:
- Fixed LLP handling. SRL-7430 and similar checks now return a result.
- You are only charged when you get a result. A retry with the same submission_id is never charged twice.
- We are crediting the 40 checks wrongly charged on 26 and 27 Nov (INR 240).

What we suggest on your side:
- Keep sending the same submission_id when you retry. That is now safe.
- Space retries out, for example after 1, 5 and 15 minutes, or retry failed items at the end of the batch.
- Do not retry 400 errors. They mean the request itself needs changing.

You do not need to move your batch. Sorry for the trouble.

Regards,
idto Support
