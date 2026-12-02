# SigCare feedback webhook — contract for the application team

When a user approves an OCR record in the application, send the **approved output**
back to SigCare: the same JSON SigCare delivered, with the user's corrections applied.
SigCare compares it with what it originally sent and uses the differences to approve
new form templates and to learn how to read text and handwriting better. Send
**every** approval, including records the user approved without changing anything:
unchanged approvals are what tell SigCare a new form layout is being read correctly.

| | |
|---|---|
| Method / path | `POST /api/v1/feedback` |
| Auth | `ACCESS-TOKEN: <JWT>` (HS256, shared secret) |
| Body | the approved output (see section 3) |
| Content type | `application/json` |

## 1. When to call

Once per approval, when the user approves. You can send one prescription at a time or
a whole job once all its prescriptions are approved. If a user edits an approved record
again, send it again: a changed record is a new approval; an identical repeat is
recognised and not counted twice.

## 2. Authentication

Same scheme as the SigCare → Healthya intake API, in the other direction. Sign a
short-lived JWT with the shared secret (exchanged out of band, 32+ characters):

| Claim | Required | Notes |
|---|---|---|
| `iat` | yes | issued-at, unix seconds |
| `exp` | yes | at most 10 minutes after `iat` |
| `code` | recommended | a new UUID per request; a token is accepted once |
| `iss` | only if agreed | e.g. `healthya`, when SigCare sets `SIGCARE_FEEDBACK_JWT_ISSUER` |

```python
import time, uuid, jwt, requests
now = int(time.time())
token = jwt.encode({"iat": now, "exp": now + 300, "code": str(uuid.uuid4())}, SECRET, algorithm="HS256")
requests.post(f"{BASE_URL}/api/v1/feedback", json=approved_output, headers={"ACCESS-TOKEN": token}, timeout=30)
```

## 3. Body: the approved output

Send exactly the structure SigCare delivered, with the user's corrections in place.
Any of these shapes is accepted:

**Values with coordinates.** SigCare delivers every value read from the page as
`{"value": ..., "coordinates": [{"page": 1, "points": [4 corner points]}]}` (fields
such as `patient_name`, `date_of_birth`, `postcode` and every table field such as
`drug_name` or `dose`). Send it back in the same shape with the corrected **value**;
the coordinates may be left as delivered, changed or dropped: they are ignored. Plain
values (`"patient_name": "Mr John Smith"`, as in the examples below) are accepted too.

**a) One prescription record** — the prescription JSON as delivered (`results[].prescription`):

```json
{
  "site_name": "HMP Example", "patient_name": "Mr John Smith", "date_of_birth": "19 Dec 1990",
  "prisoner_number": "A1234BC", "in_possession": [ { "drug_name": "Sertraline 50mg tablets", "dose": "1 daily" } ],
  "not_in_possession": [], "allergy": [], "prescription_number": "2",
  "prescription_location": "s3://.../split_prescriptions/uploaded_002.pdf"
}
```

**b) A job result** — the whole result SigCare delivered, after approval:

```json
{ "job_id": "3f2a9c...e1",
  "results": [ { "prescription_number": 1, "extraction_id": "3f2a9c...e1-001", "prescription": { "...": "..." } },
               { "prescription_number": 2, "extraction_id": "3f2a9c...e1-002", "prescription": { "...": "..." } } ] }
```

**c) A list** of records and/or job results (up to 50 prescriptions per call).

**How SigCare finds the original** (first that applies): `extraction_id` beside the
prescription in a job result; the job's `job_id` with the record's `prescription_number`;
or the record's own `prescription_location`. Keep `prescription_location` in the record.

**Prescription number and file name.** Every approved record is stored with its
`prescription_number`, `file_name` and the date SigCare extracted it, taken from what
SigCare sent. Keep `prescription_number` and `file_name` in the record as delivered: if
they differ from the prescription the record was matched to, the record is rejected
(`400`, "does not match") so an approval can never be filed against the wrong
prescription. If you leave them out, SigCare fills them in.

**Optional fields** you may add beside the record's fields (or at the top of a job
result): `approved_by` (the approving user's id — letters, digits, `. _ : -`; no names
or emails; default `application`), `approved_at` (ISO-8601 UTC; default time
received), `feedback_id` (your own id for the approval; must not contain personal data)
and `comment`.

**What is compared:** `patient_name`, `date_of_birth`, `prisoner_number`, `site_name`,
`address`, `prescription_date`, and every row of `in_possession`, `not_in_possession`
and `allergy`, field by field (rows are matched by drug name / allergy, so reordering is
fine; added and removed rows count as corrections). Confidence fields, counts and flags
are ignored, as is `other_columns` (columns SigCare has no field for), and case and
spacing differences are not treated as corrections. Where a
value was delivered with a `[handwritten: ...]` marker, send the value the user settled
on — this is how SigCare learns to read handwriting.

## 4. Responses

One prescription:

| Status | Meaning |
|---|---|
| `200` | `status` is `accepted` or `duplicate` |
| `400` | validation errors in `errors` (nothing stored) |
| `401` | missing, invalid, expired, too long-lived or reused token |
| `404` | SigCare has no record of that prescription (unknown id/location, older than the 90-day retention, or extracted before the feedback loop was switched on) |
| `413` | body too large or more than 50 prescriptions |
| `503` | feedback loop switched off or not configured on SigCare's side; retry later |

```json
{ "feedback_id": "auto-5d1e...", "status": "accepted", "extraction_id": "3f2a9c...e1-002",
  "prescription_number": "2", "file_name": "uploaded_002.pdf", "extraction_date": "2026-11-26T14:03:11Z",
  "stored_as": "feedback/2026/Nov/27/3f2a9c...e1-002-9b1c4e7a2d10.json.enc",
  "outcome": "approved_with_template_corrections", "effect": "correction_collected",
  "template_id": "tpl_4b1d0c9e2a77", "template_version": 1, "template_status": "provisional",
  "change_counts": {"mapping": 1, "ocr": 0, "handwriting": 0, "other": 0},
  "review_window": {"state": "open", "feedback": 3, "feedback_limit": 20, "approvals": 2,
                    "corrections": 1, "ends_by": "2026-12-03T09:12:40Z", "retraining": "queued",
                    "current_version": 1} }
```

`effect` (informational):

| Value | Meaning |
|---|---|
| `counted` | approval collected in a new template's review window |
| `correction_collected` | correction collected in a new template's review window; the template is retrained from all feedback collected so far |
| `remap_requested` | correction on an approved (active) form; it is relearned and reviewed again |
| `recorded` | kept for learning; no change to the form template |
| `stale_version` | the form template had already been replaced when this arrived; kept for learning |
| `no_template` | extracted with the template repository off; kept for learning |

`review_window` is present while the form is in its review period (7 days or 20
feedbacks, whichever comes first): how many feedbacks have arrived and whether
retraining on them is `queued`, `done` or `not_needed`. Outputs of the form stay
flagged for review until the window ends.

`outcome` is `approved_unchanged`, `approved_with_other_corrections` (OCR misreads,
handwriting resolutions, site/address/date edits) or `approved_with_template_corrections`
(a value was missing, in the wrong field, or a row was missed or extra). These are
informational; no action is needed.

A job result or a list (even with only one prescription in it): always `207`, one result each:

```json
{"summary": {"accepted": 2, "duplicate": 0, "rejected": 1},
 "results": [ {"feedback_id": "...", "status": "accepted", "...": "..."},
              {"feedback_id": null, "status": "rejected", "errors": ["..."]} ]}
```

**Retries:** on network errors, `5xx` and `503`, resend the same body with a new token;
duplicates are detected. Do not retry `400` or `404` unchanged.

## 5. Checking a feedback

`GET /api/v1/feedback/{feedback_id}` (same token) returns its prescription number,
file name, extraction date, outcome and, when a template correction was made, whether
SigCare has relearned the form yet (`relearning`: `queued`, `done`, `failed`), plus the
form's `review_window` while it is in review. It returns no patient data.

## 6. What SigCare does with it

* **Template approval** — a new form template is reviewed for 7 days or 20 feedbacks,
  whichever comes first (at least one feedback is needed). Every feedback in that period
  is collected, and each one retrains the template straight away from all the feedback
  collected so far (once any of it has corrections). Outputs stay flagged for review
  until the period ends; then the form is approved. A correction on an approved form
  sends it back to be relearned and reviewed again.
* **Learning** — on the last day of each month SigCare learns from all collected
  approvals: recurring OCR misreads in medication and allergy fields, and how users
  resolve handwritten changes. New rules are used only if they reproduce users'
  approved values at least as well as before and break none. Records stay flagged for
  review where they were before; learning never removes a review flag.

## 7. Data protection

The approved output contains special category health data. Send it only over HTTPS
to the agreed SigCare URL. SigCare keeps each approved record encrypted (AES-256-GCM,
plus S3 server-side encryption) in AWS London, in the feedback folder of the day it was
received, together with the OCR output it was compared with, as labelled data for
evaluation and learning, and deletes it after the agreed retention period (365 days by
default). Form templates
and learned rules contain no personal data, and no personal data is sent to any AI model.
