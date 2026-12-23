# Template repository, Nova, the feedback loop and monthly learning

Every prison and healthcare provider prints its own prescription form. This feature
keeps one **template** per form layout, recognises which template each incoming
prescription uses, learns the labels of new layouts (with Amazon Nova where the
extraction rules don't know them), and learns from the records users approve:
approvals sign off new templates, and a month-end learning run improves how text and
handwriting are read.

Two switches in `.env`, both **off by default**:

| Switch | Turns on |
|---|---|
| `SIGCARE_TEMPLATES_ENABLED` | template matching/creation, review flags for new templates, the ledger |
| `SIGCARE_FEEDBACK_ENABLED` | the whole feedback loop: the webhook, the month-end learning run and the use of learned rules |

With both off, extraction is exactly what it was in 0.x.

## 1. What happens to each prescription

```
Textract (unchanged) ─► label inventory ─► match against template repository
                         (no personal data) │
        exact layout / similarity ≥ 0.85 ───┤──► use template (no Nova call)
        similarity 0.60–0.85 ───────────────┤──► Nova confirms ──► use template, or new
        below 0.60 ─────────────────────────┘──► new template
                                                   rules map known labels; Nova maps the rest
                                                   saved immediately as provisional
extraction rules + template's learned labels ─► empty patient fields read at template label positions
─► review reasons (new/suspect template) ─► prescription JSON (unchanged contract)
─► learned rules applied (feedback loop on) ─► ledger
```

* **Label inventory** — printed labels only (form keys, table column headers, section
  titles, text before a colon) with their positions. See section 7 for how personal
  data is kept out.
* **One template per form layout per site** — the site (establishment) is read from the
  page header first, and a page is matched only against templates of the same site
  (a misread letter in the site line is tolerated; an unreadable site matches only
  templates with no site). The same printed form used by two prisons is two templates.
  The site name is stored with the template (`site`); a site line that could name a
  person is kept only as a hash.
* **Similarity** — the form's own labels (55%), the column headings of the tables
  both pages have, compared table by table (30%), and where the shared form labels
  sit relative to each other (15%). Positions are relative: the shared labels of the
  page are first lined up with the template's (the best shift, and a zoom of 0.8–1.25),
  page by page, and then each label's remaining distance is measured. A scan that is
  offset, cropped or zoomed differently scores as the same form; labels arranged
  differently still lose the position score. A table only one page carries (in
  possession, not in possession, allergies) does not count against the match, and
  labels compare without spaces (OCR's "Startdate" is "Start date").
* **Using a template** — its labels are *added* to the aliases in `schemas.py` for that
  extraction only (context-local, safe with parallel Textract threads), e.g. the form's
  "Inmate Ref" becomes an alias of `prisoner_number`. Patient fields still empty
  afterwards are read beside or below the template's label position.
* **Nova** — `SIGCARE_NOVA_MODEL=lite` (default) or `pro`. Both run in-Region in London
  (`amazon.nova-lite-v1:0`, `amazon.nova-pro-v1:0`). Called only to confirm a borderline
  match or map labels the rules don't recognise exactly. It receives the label inventory
  only: never a page image, never a patient value.
* **Output contract** — the prescription JSON keys are unchanged. A new or suspect
  template adds a reason to `review_reason`. Beside each prescription in the job result
  there are two new keys: `extraction_id` and `template` (id, version, status, match
  route, number of learned corrections applied).

## 2. Template approval (the template lifecycle)

### The review window of a new template

A new template opens a **review window: 7 days or 20 feedbacks, whichever comes first**
(strict: the 7-day end also needs at least 1 feedback, so a template nobody has
reviewed stays in review). Throughout the window:

* **every feedback is collected**, approvals and corrections alike, whichever version
  of the template produced the output;
* **every feedback retrains the template straight away** from **all** the feedback
  collected in the window so far, once at least one of them has a correction. The
  worker checks for new window feedback on every poll (`SIGCARE_S3_POLL_SECONDS`), so
  retraining does not wait for the window to end or for the month end;
* **the review message stays on every output** of the template, saying how many
  feedbacks have come in, how many had corrections and where retraining on them
  stands: in progress, being retried, completed (with the time and the new version, or
  that the corrections confirmed the template) or failed. Once the feedback target is
  met, the message says the review is complete and the template becomes active as soon
  as the last retraining finishes. The worker retrains before it picks up new files, so
  the next prescription of the form is normally read with the active template.

```
feedback 1 (correction) ─► retrain on {1}          ─► v2 (provisional, still in review)
feedback 2 (approval)   ─► retrain on {1, 2}       ─► unchanged, or v3
feedback 3 (correction) ─► retrain on {1, 2, 3}    ─► v3 …
   …
20th feedback, or day 7 ─► last retrain finishes   ─► latest version becomes active
                                                      review message removed
```

**How a retrain works.** Each collected document is re-read once by Textract from its
split PDF in S3; SigCare finds each approved value on the page and records the printed
label beside, below or above it (labels only — the values are not kept; see section 7).
The documents then vote on the label of every field any reviewer corrected —
approvals vote too, for the labels they confirm — so one odd scan does not decide a
label. Fields no document resolves are passed to Nova **by field name only**. If the
vote reads the form exactly as the current version does, no new version is made;
otherwise the new version replaces the previous one (`superseded`) and the window
carries on with its original start date and counts — it does not restart.

The window ends at the 20th feedback, or after 7 days with at least 1 feedback. The
latest version becomes `active` as soon as the retrain that includes the last feedback
has finished. Feedback arriving after that is stored for the dataset (section 4) only.

### Statuses

| Status | Outputs flagged? | Becomes |
|---|---|---|
| `provisional` | yes, with the review-window message | `active` when its review window ends and the last retrain has finished; `superseded` when a retrain produces a newer version |
| `active` | only for the usual reasons | `suspect` when a correction is requested |
| `suspect` | yes | `superseded` once the corrected version is learned |
| `superseded` | yes, while it is still the latest version | replaced by the corrected version |

**A correction on an active template** (`SIGCARE_TEMPLATE_RELEARN`): the template turns
`suspect` and the correction is queued; it is relearned in the month-end learning run
(`monthly`, default) or at the next hourly housekeeping (`immediate`), from up to 5
corrected documents voting the same way. The corrected version starts as `provisional`
with a **new review window** (7 days or 20 feedbacks), handled exactly as above; its
review message reads "Corrected template …".

If retraining fails 5 times in a row (for example the split PDF is no longer in S3) the
template stays in review and an SNS alert is sent; the next feedback queues it again.
Templates with no feedback for 14 days also raise an SNS alert (`SIGCARE_ALERT_TOPIC_ARN`).
`sigcare-templates show <template_id>` shows the window (counts, start, retrain state);
`sigcare-templates retrain` runs pending retrains by hand.

## 3. The feedback webhook

The application posts the **approved output** — the JSON SigCare delivered, with the
user's corrections — to `POST /api/v1/feedback` (contract: `docs/FEEDBACK_WEBHOOK.md`).
A single prescription record, a whole job result or a list are accepted. For each
prescription SigCare finds what it originally sent (ledger, 90 days) and classifies
every difference:

| Category | Example | Effect |
|---|---|---|
| `mapping` | prisoner number empty → `A1234BC`; drug in wrong column; row missed or extra | template **correction**: retrains the template in its review window, or a correction request on an active template |
| `ocr` | `Sertra1ine` → `Sertraline` (≥ 80% similar) | counts as approval; learned from at month end |
| `handwriting` | user resolved a `[handwritten: …]` value | counts as approval; learned from at month end |
| `other` | site name, address, prescription date | counts as approval |

Every approval is kept, encrypted, as **one file per approved record in the feedback
folder of the day it was received**: `feedback/<yyyy>/<MMM>/<dd>/<extraction id>-<id>.json.enc`
(London date, month names as in the S3 worker's day folders: `SIGCARE_S3_TIMEZONE`,
`SIGCARE_S3_MONTH_CASE`). Each file holds:

| Field | Content |
|---|---|
| `prescription_number`, `file_name`, `extraction_date` | which prescription, which split PDF, when SigCare extracted it |
| `extraction_id`, `prescription_location`, `original_pdf_location` | where it came from |
| `ocr_output` | the prescription JSON SigCare sent |
| `ocr_output_raw` | what extraction read before learned rules changed it (only when they did) |
| `approved_output` | the prescription JSON the user approved |
| `differences` | every field that differs, with its category |
| `template`, `outcome`, `effect`, `change_counts` | which template, and what the approval did to it |
| `feedback_id`, `received_at`, `approved_at`, `approved_by`, `source`, `comment` | the approval itself |

The prescription number, file name and extraction date come from what SigCare sent; a
record whose own `prescription_number` or `file_name` disagrees is rejected, and so is
one whose prescription has no number. A small index entry per feedback (no patient
data) records the outcome and where the file is, for duplicate checks and status
lookups. Export a day or a month: `sigcare-templates feedback export --date 2026-11-27
--out feedback-2026-11-27.jsonl.enc` (or `--month 2026-11`).

## 4. Monthly learning (OCR and handwriting)

On the **last day of each month after 22:00 London time** (`SIGCARE_LEARNING_RUN_HOUR`,
`SIGCARE_LEARNING_TIMEZONE`) the worker's hourly housekeeping starts the learning run
over **all collected feedback**. A month missed because the worker was down is caught
up the next time it runs; a run is claimed in the store first, so it never runs twice.
`sigcare-templates learn` runs it by hand (`--dry-run` to see the report only).

It learns three things:

1. **Reading templates** — relearns corrected active templates (section 2, in
   `monthly` mode). New templates are retrained at once, during their review window.
2. **Reading text (OCR)** — word fixes users keep making in medication and allergy
   fields, from the raw OCR output (before any learned rule): `Sertra1ine` →
   `Sertraline`, `5Omg` → `50mg`; and a vocabulary of approved drug and allergy names.
3. **Reading handwriting** — misread handwritten words, and how users resolve a printed
   value with a handwritten change (`28 days [handwritten: 7]`): they keep the
   handwritten part, the printed part or both. Learned per template and field, with a
   general rule as fallback.

**How a rule set is accepted.** The reward is agreement with what users approved:

* a rule needs ≥ 3 supporting corrections (`SIGCARE_LEARNING_MIN_SUPPORT`) and ≥ 90%
  agreement (`SIGCARE_LEARNING_MIN_CONSISTENCY`);
* rules are learned from the older feedback and tested on the newest 20%
  (`SIGCARE_LEARNING_HOLDOUT`), which they have not seen;
* the new rules are used only if, on that test set, they match at least as many
  approved values as both "no rules" and the current rules, and break none;
* any single rule that turns a value users approved as correct into a wrong one is
  dropped; the final rules are then learned from all feedback with the same filter.

**Safety limits on rules:**

* never applied to patient identity, prescriber/issuer names or free-text notes;
* a word fix may change look-alike characters (O/0, l/1, S/5, …) but never adds,
  removes or changes a digit, so `500mg` can never become `50mg`;
* a drug name is snapped to the approved vocabulary only when it is ≥ 92% similar, clearly
  closer than any other name, and its digits are identical;
* rules are applied after the review reasons are worked out: they never clear a review
  flag, so a record flagged for handwriting is still reviewed;
* `SIGCARE_APPLY_LEARNED_RULES=false` learns and reports without changing any output.

Each run stores a report (counts only, no patient data):
`sigcare-templates report --month 2026-11`; the rules in use: `sigcare-templates model`.

## 5. Storage and encryption

Everything is kept in the S3 location set aside for templates,
`SIGCARE_TEMPLATE_S3_URI=s3://<bucket>/<prefix>/` (`SIGCARE_TEMPLATE_STORE=s3`).
`SIGCARE_TEMPLATE_STORE=local` keeps the same layout in a folder, for development only.

```
s3://<bucket>/<prefix>/
  templates.json.enc   templates, review windows (counts, feedback ids, field names), layout locks,
                       relearning queue, learning-run markers                       (no personal data)
  ledger/<hash>.enc    one per extraction: the record sent, and a location lookup  (deleted after 90 days)
  feedback/<yyyy>/<MMM>/<dd>/<extraction id>-<id>.json.enc
                       one per approved record, in the folder of the day received:
                       number, file name, extraction date, OCR output, approved output,
                       differences                                                  (deleted after 365 days)
  feedback-index/<hash>.enc  per approved record: outcome and file location (no patient data)
  learning/<hash>.enc  learned rules and monthly reports                            (no personal data)
  evidence/<hash>.enc  per document collected in a review window: the printed labels found
                       beside its approved values, so each PDF is read by Textract once
                       (labels only; deleted when the window ends, or with the feedback)
  datakey.kms          only with SIGCARE_TEMPLATE_KMS_KEY_ID: the data key, wrapped by KMS
```

**Feedback in its own folder.** Set `SIGCARE_FEEDBACK_S3_URI` (S3 store only) to keep the
dated feedback files in a top-level folder beside the templates instead of under them:

```
s3://sigcare-test-bucket/templates/   SIGCARE_TEMPLATE_S3_URI: everything above except the dated files
s3://sigcare-test-bucket/feedback/    SIGCARE_FEEDBACK_S3_URI: <yyyy>/<MMM>/<dd>/<extraction id>-<id>.json.enc
```

It must be a folder (not the bucket root, where it would sit among the worker's day
folders) and must not overlap the template prefix. The instance role needs the same S3
permissions on it (`FeedbackPrefix` in `deploy/templates/instance-permissions.yaml`).
Files already stored under `<prefix>/feedback/` are not moved: copy them across with
`aws s3 cp --recursive` before switching if they must be kept.

* **Encryption** — every object is AES-256-GCM encrypted by the application before
  upload (key: `SIGCARE_TEMPLATE_ENCRYPTION_KEY`, from `sigcare-templates generate-key`,
  or a KMS-wrapped data key via `SIGCARE_TEMPLATE_KMS_KEY_ID`), and S3 encrypts it again
  (SSE-KMS: the AWS-managed `aws/s3` key, or your key in `SIGCARE_TEMPLATE_S3_KMS_KEY_ID`).
  Object names are hashes, except the dated feedback files, which are named by extraction
  id (job hash and prescription number); no patient detail appears in any name.
* **Fail closed** — with templates on and no key, or no S3 location, the api and worker
  refuse to start. A wrong key fails at start-up too.
* **api and worker together** — writes use S3 conditional requests: the templates object
  is written only if nobody changed it since it was read (otherwise re-read and retried),
  and a new record object only if it does not exist yet. No database or lock service.
* **Rotation** — old key in `SIGCARE_TEMPLATE_ENCRYPTION_KEY_PREVIOUS`, new one in
  `SIGCARE_TEMPLATE_ENCRYPTION_KEY`, restart, `sigcare-templates rekey`, remove the old key.
* **The bucket** — private, in eu-west-2, Block Public Access on, versioning recommended
  (it keeps earlier copies of the templates object). Keep the key separately: without
  it the store cannot be read.

## 6. Operations and deployment

```bash
sigcare-templates list [--status provisional]     # templates and their counters
sigcare-templates show tpl_4b1d0c9e2a77            # latest version, labels, anchors, review window
sigcare-templates retrain                          # retrain templates with new review-window feedback now
sigcare-templates housekeeping                     # retrain, promote, alert, learning check, delete expired data
sigcare-templates learn [--dry-run]                # run the learning now
sigcare-templates model | report --month 2026-11   # rules in use / a run's report
sigcare-templates feedback approve --extraction-id <job_id>-002 --by jsmith   # manual approval
sigcare-templates feedback submit approved.json [--url https://<host>/api/v1/feedback]
sigcare-templates feedback export --date 2026-11-27 --out fb.jsonl.enc   # or --month 2026-11 (encrypted)
sigcare-templates generate-key | rekey
```

CloudWatch metrics (namespace `SigCare/<Environment>`): `FeedbackAccepted`,
`FeedbackDuplicate`, `FeedbackRejected`, `TemplateCorrections`, `TemplatesRetrained`,
`TemplateRetrainFailures`, `TemplatesPromoted`, `TemplatesAwaitingReview`, `TemplatesRelearned`.

**Deployment**

1. Create (or choose) the private template bucket/prefix in eu-west-2.
2. Instance-role permissions for that location, Nova Lite/Pro, alerts and optional KMS:
   `aws cloudformation deploy --stack-name sigcare-staging-template-permissions --template-file deploy/templates/instance-permissions.yaml --capabilities CAPABILITY_NAMED_IAM --parameter-overrides InstanceRoleName=<role> TemplateBucketName=<bucket> TemplatePrefix=templates/`
3. Enable model access for Nova Lite and/or Nova Pro in the Bedrock console (eu-west-2).
4. `.env`: `SIGCARE_TEMPLATES_ENABLED=true`, `SIGCARE_TEMPLATE_S3_URI=s3://<bucket>/templates/`,
   `SIGCARE_TEMPLATE_ENCRYPTION_KEY=<generate-key output>`, `SIGCARE_NOVA_MODEL=lite|pro`,
   `SIGCARE_ALERT_TOPIC_ARN=<topic>`. Keep a copy of the key in your secrets manager.
5. Feedback loop: a 32+ character `SIGCARE_FEEDBACK_JWT_SECRET` shared with the
   application team out of band, then `SIGCARE_FEEDBACK_ENABLED=true`.
6. **Expose only the feedback path**: publish `/api/v1/feedback` over HTTPS (ALB or
   reverse proxy) restricted to the application's IP ranges; keep the rest internal.
7. Rebuild the image and restart both containers (`docker compose up -d --build`).

## 7. Data protection (for the DPIA)

**Templates and learned rules contain no personal data.** A template holds printed label
texts, their positions, the field each maps to, counters and dates. A text is never kept
as a label when it contains a digit or `@`, contains a title or salutation (Mr, Mrs, Dr…),
equals or (two words or more) appears inside any value on the same page (or, when
relearning, any approved value), or is a section heading without form vocabulary. Learned
rules hold medication and allergy words, counts and template ids only; reports hold counts.

**Review-window evidence contains no personal data either**: for each collected document
it keeps the labels found beside the approved values (label text, position, field), not
the values, under the same filter; it is deleted when the window ends.

**No personal data is sent to Nova** — only the filtered label inventory, and the names
of corrected fields. No page images, no values. Both model choices run in London.

**Personal data that is stored**, encrypted at rest in the S3 template location:

| Data | Why | Retention |
|---|---|---|
| Ledger: the prescription record sent downstream | compare with the approved record | `SIGCARE_LEDGER_TTL_DAYS` (90), then deleted |
| Feedback files (`feedback/<date>/`): approved record, OCR output sent, differences, prescription number, file name, extraction date, approving user id | template approval and learning | `SIGCARE_FEEDBACK_RETENTION_DAYS` (365), then deleted with their index entry; day folders older than the period are swept too |

Agree both periods with your DPO; housekeeping deletes expired objects hourly. If the
bucket has versioning on, add a lifecycle rule that expires noncurrent versions under the
prefix (e.g. after 30 days) so deleted records do not linger as old versions. Raw Textract
blocks are still never stored; relearning re-reads the split PDF already kept in S3.

## 8. Limitations and tuning

* A label that is neither a form key, a column header, a title nor followed by a colon
  (e.g. "Prison Ref" alone with the value underneath) is learned from the first
  approved records that correct that field, not on first sight.
* An approval can only vote for a field it has a value for: if a new template reads a
  field as empty and users approve it empty, that field is not learned until someone
  corrects it.
* Retraining re-reads each collected split PDF once (up to 20 Textract reads per new
  template, `SIGCARE_TEMPLATE_WINDOW_MAX_DOCS` caps bursts at 50).
* The personal-data filter is deliberately strict: a genuine label that equals a value
  on the page, or a heading without form vocabulary, is not used.
* Learning needs volume: with fewer than 6 approved records the run keeps the current
  rules, and a rule needs at least 3 consistent corrections.
* In `monthly` relearning mode a corrected **active** template keeps flagging its outputs
  until the month-end run; use `immediate` for faster turnaround. New templates are not
  affected: they are retrained as feedback arrives.
* Thresholds (`SIGCARE_TEMPLATE_MATCH_*`, `SIGCARE_FEEDBACK_OCR_SIMILARITY`,
  `SIGCARE_LEARNING_*`) are starting values; calibrate them on real forms.
