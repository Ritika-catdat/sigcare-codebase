# Changelog

## Unreleased

**Template matching uses relative label positions.** The position part of the match score
(15%) no longer compares where labels sit on the page. It first lines up the shared form
labels with the template's (the best shift, plus a zoom of 0.8–1.25, page by page), then
measures each label's remaining distance (`templates/fingerprint.py`). A scan that is offset,
cropped or zoomed now scores as the same form (a 10% offset scored 0.90 before and now
scores 1.0). Fewer Nova calls and fewer duplicate templates result. Labels arranged
differently still lose the position score.

**The review alert says where retraining stands.**
- While collecting feedback, the alert says whether retraining on the corrections is in
  progress, being retried, completed (with the time and the new version) or failed.
- Once the feedback target is met it says `review complete (5 of 5 feedbacks, …)` and that
  the template becomes active when retraining completes. It no longer repeats the target
  as if more feedback were needed.
- The worker now retrains before it picks up new files. A template whose review has just
  completed is active for the next prescription of that form.

**Breaking change to the prescription JSON:** every value read from the page is now
delivered as `{"value": ..., "coordinates": [...]}` instead of a plain value, so a reader
can show where on the page each value came from (`prescription_ocr/coordinates.py`).

- `coordinates`: one entry per page, each `{"page": n, "points": [4 corners]}`. The corners
  run top-left, top-right, bottom-right, bottom-left, as fractions of the page (0–1). The
  page is the page of the split prescription PDF.
- Covers the site name, the address and its parts, the patient name and its parts, the
  date of birth, the prisoner number and the prescription date (with their `_transformed`
  forms), every field of every in-possession, not-in-possession and allergy record, and
  each handwritten note's `note`.
- Every `review_reason` entry is `{"value": "<reason>", "coordinates": [...]}` too, pointing at
  what it is about: the record or field, the handwritten notes, the table, the identity
  fields, or the lines read with low confidence. It can have several boxes, and has `[]` when
  it concerns the whole prescription (a missing field, a new template, Textract warnings).
- Confidences, counts, `flag_for_review`, file names and locations stay plain values.
- An empty value has `"coordinates": []`.
- The box covers the words of the value, not its printed label.
- Inside SigCare nothing changes: review rules, learned rules, the ledger and feedback
  work on plain values. The feedback webhook accepts records in either shape.
- **Downstream readers (Healthya intake) must read `field.value`.**

**In-possession and not-in-possession tables are read whatever column headings they print:**
- every record has a new key `other_columns`: one `{"column_header": "<printed heading>",
  "value": {"value": ..., "coordinates": [...]}}` per column the schema has no field for
  (e.g. "Route", "Directions"); `[]` when every column is known. Known fields are unchanged.
- a short table ("Drug name | Script Notes") that does not score as a known table is read
  as in possession / not in possession when the heading printed right above it says so
  ("IN Possession Prescriptions", "NOT in Possession ..."); it was dropped before.
- a printed "IN Possession ..." / "NOT in Possession ..." heading right above a medicine
  table decides which of the two it is, also when its columns point the other way (a
  form whose in-possession table prints an administration column and an end date).
- a column with no printed heading is not delivered (it is text Textract split off a
  neighbouring cell).
- allergy records are unchanged. The feedback comparison ignores `other_columns`.

**Dose, duration and quantity as amount and unit of measure.** Every in-possession and
not-in-possession record gains six fields, each placed right after the field it comes from:
`Dose_Amount`, `Dose_UoM` (after `dose`), `Duration_Amount`, `Duration_UoM` (after
`days_duration`), `Quantity_Amount`, `Quantity_UoM` (after `quantity`).
- "28 tablet" -> "28" / "tablet"; "1 pack of 250 mls" -> "1" / "pack of 250 mls";
  "2 tablets at 08:00" -> "2" / "tablets"; "1-2 tablets" -> "1-2"; "One capsule" -> "1".
- A duration printed as a bare number ("28") gets the unit "days" (the column is days).
- A not-in-possession dose left empty is read from its administration dose / time description.
- A value that does not start with an amount ("As directed") gives "" / ""; the original
  field is unchanged. With a handwritten change beside a printed value, the printed part
  is used (the record is flagged for the handwriting).
- Delivered as value + coordinates like the field they come from, each boxed on its own words.
- Recomputed when a learned rule corrects the dose, duration or quantity. Allergy records
  are unchanged; the feedback comparison ignores the six fields.

Coordinates of pages scanned sideways or upside down are given on the upright page.

Front-sheet detection: a page Tesseract cannot read but that is not blank is read again by
Textract (`SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK`), so a scanned charging sheet is removed.
Templates are kept per form layout per site. `SIGCARE_FEEDBACK_S3_URI` keeps the feedback
files in their own folder.

Fix: a Nova Lite answer that gave a column as `{"label": "L5"}` (or a list) instead of
`"L5"` stopped the template check ("Template check could not run: TypeError"). Such
answers are now read, and any unexpected Nova failure falls back to the rules, so the
template is still created ("mapped by rules only").

Review reasons no longer name the template: "New template: outputs are reviewed …",
"Corrected template: …", "Template match not confirmed (similarity 0.82)". The template
id and version stay in the job result's `template` details beside each prescription.

## 2.0.0 — 2026-11-27

Enhancement release: form template repository with Amazon Nova (Lite or Pro), a feedback
webhook through which the application returns user-approved outputs, and learning from
those approvals: each new template is retrained from all the feedback collected in its
review window (7 days or 20 feedbacks, whichever comes first) as every feedback arrives,
and a month-end learning run reads text and handwriting better. Everything is **off by default**; with it off, behaviour and the
prescription JSON are identical to 0.x.

Every approved record is stored as its own encrypted file in the S3 feedback folder of
the day it was received (`feedback/<yyyy>/<MMM>/<dd>/`), with its prescription number,
file name and extraction date, the OCR output sent and the user-approved output.

Data protection: templates, the ledger, feedback and learned rules are kept encrypted
(AES-256-GCM in the application plus S3 server-side encryption) in the S3 location set
aside for templates; templates and learned rules contain no personal data; Nova receives
printed labels only (no page images, no values); expired data is deleted.

### Upgrade notes
* No breaking changes. The prescription JSON contract (`output_contract.build_output`) is unchanged.
* When templates are enabled, each entry in the job result's `results[]` gains two keys beside
  `prescription`: `extraction_id` and `template`.
* The application sends approved outputs back as delivered (a prescription record, a job result
  or a list) to `POST /api/v1/feedback`; see `docs/FEEDBACK_WEBHOOK.md`.
* To enable: create/choose the private template bucket and prefix, deploy
  `deploy/templates/instance-permissions.yaml`, enable Nova Lite/Pro model access in Bedrock
  (eu-west-2), generate a store key (`sigcare-templates generate-key`), set the new
  `SIGCARE_TEMPLATE*`, `SIGCARE_NOVA_*`, `SIGCARE_FEEDBACK_*` and `SIGCARE_LEARNING_*`
  variables (see `.env.example`), rebuild the image and restart both containers. With
  templates on and no key or no S3 location, the containers refuse to start.
* Publish only `/api/v1/feedback` to the application (HTTPS, IP-restricted).
* New dependency: `cryptography`. Test dependencies in the `dev` extra (`pip install ".[dev]"`).
* Docs: `docs/TEMPLATES_AND_FEEDBACK.md`; contract for the application team: `docs/FEEDBACK_WEBHOOK.md`.

Switches: `SIGCARE_TEMPLATES_ENABLED` (templates) and `SIGCARE_FEEDBACK_ENABLED` (webhook,
month-end learning and use of learned rules); `SIGCARE_NOVA_MODEL=lite|pro`. Tests: the
original 119 pass untouched; 132 new (251 total).

### New
| Path | Purpose |
|---|---|
| `src/prescription_ocr/templates/config.py` | Settings (env): store, Nova lite/pro, lifecycle, feedback switch, learning schedule and thresholds |
| `src/prescription_ocr/templates/crypto.py` | AES-256-GCM encryption, key from env or KMS envelope, key rotation |
| `src/prescription_ocr/templates/store.py` | Encrypted store on S3 (conditional writes, shared by api and worker) or a local folder; retention purge; jittered backoff on write conflicts |
| `src/prescription_ocr/templates/fingerprint.py` | Label inventory with personal-data filter, layout hash, layout similarity |
| `src/prescription_ocr/templates/nova.py` | Nova Lite/Pro via Bedrock Converse (labels only): match confirmation and label→field mapping |
| `src/prescription_ocr/templates/lifecycle.py` | Review window (7 days or 20 feedbacks, whichever first; ≥1 feedback), provisional / active / suspect / superseded rules |
| `src/prescription_ocr/templates/engine.py` | Match-or-create, label overlay, anchor reading, review reasons, learned rules, ledger, housekeeping |
| `src/prescription_ocr/templates/feedback.py` | Approved-output intake and comparison, dated feedback files (number, file name, extraction date, OCR and approved output), lifecycle effects, review-window retraining on every feedback from all the window's feedback (document voting, labels cached per document), queued relearning of active templates |
| `src/prescription_ocr/templates/learning.py` | Month-end learning run: OCR word fixes, drug/allergy vocabulary, handwriting fixes and policies; held-back testing |
| `src/prescription_ocr/templates/cli.py` | `sigcare-templates`: list/show/retrain/housekeeping, learn/model/report, manual feedback, encrypted export, generate-key, rekey |
| `src/sigcare_quality/feedback_api.py` | `POST /api/v1/feedback`, `GET /api/v1/feedback/{id}` (HS256 JWT) |
| `deploy/templates/instance-permissions.yaml` | Instance-role policy: S3 template location, Nova Lite/Pro, SNS alerts, optional KMS |
| `docs/TEMPLATES_AND_FEEDBACK.md`, `docs/FEEDBACK_WEBHOOK.md` | How it works / contract for the application team |
| `tests/test_templates_feedback.py`, `tests/test_feedback_webhook.py`, `tests/test_feedback_records.py`, `tests/test_template_store.py`, `tests/test_template_store_s3.py`, `tests/test_learning.py`, `tests/template_fixtures.py` | 132 tests |

### Changed
| Path | Change |
|---|---|
| `src/prescription_ocr/schemas.py` | `PATIENT`/`TABLES` became read-only views with a context-local `label_overlay()`; base aliases unchanged (`BASE_PATIENT`, `BASE_TABLES`) |
| `src/prescription_ocr/prescription_extractor.py` | `extract(..., templates=None)`; template match, overlay, anchor fill, review reasons; `process_one` applies learned rules and records the ledger |
| `src/sigcare_quality/textract_integration.py` | Uses the shared engine, applies learned rules, records the ledger, optional `meta` out-param |
| `src/sigcare_quality/processing.py` | Adds `extraction_id` and `template` beside each prescription in the job result (templates on only) |
| `src/sigcare_quality/s3_watcher.py` | Review-window retraining on every poll; hourly housekeeping (promotion, alerts, month-end learning, retention); refuses to start without a store key |
| `src/sigcare_quality/api.py` | Mounts the feedback router; refuses to start without a store key; API version 2.0.0 |
| `pyproject.toml` | Version 2.0.0, `cryptography` dependency, `sigcare-templates` script, `dev` extra (pytest, httpx, moto[s3]) |
| `src/sigcare_quality/__init__.py`, `src/prescription_ocr/__init__.py` | `__version__ = "2.0.0"` |
| `.env.example`, `README.md`, `DEPLOYMENT.md` | New settings and pointers |

## 0.x
Document integrity screening, front-sheet removal, splitting, quality/cleanup, Textract
extraction, S3 worker, Healthya intake delivery, CloudWatch observability.
