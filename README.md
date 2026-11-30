# Sigcare Document Integrity & Image Cleanup

Local first-stage tool for Sigcare.

## Does
- Checks whether the PDF opens and pages render.
- Records SHA-256 and basic PDF metadata.
- Measures rendered dimensions, brightness, contrast, sharpness/blur, blank-page likelihood and possible skew.
- Flags technical anomalies for review; does not make a definitive genuine/fake determination.
- Creates cleaned OCR-oriented page images using grayscale, mild denoising, contrast enhancement and small-angle deskew.
- Preserves the source PDF unchanged and writes TXT + JSON reports.

## Important
This is a baseline screening tool, not a trained authenticity AI model. Genuine/suspicious classification requires client-approved definitions, labelled examples and validation. It never labels a document "genuine" or "fake".
It does **not remove watermarks or erase marks from prescriptions**. It creates a separate OCR copy and preserves all marks so the original remains auditable. Watermark removal could alter evidence.

## Run the API with Docker
```bash
cp .env.example .env
docker compose build
docker compose up -d
curl http://localhost:8000/health
```
Upload a PDF: `curl -F "file=@data/input_pdf.pdf" http://localhost:8000/api/v1/quality-check`.
This returns 202 with a `job_id` straight away; poll
`GET /api/v1/quality-check/<job_id>` until `status` is `COMPLETED`, `COMPLETED_WITH_REVIEW` or `FAILED`.
Check AWS/Textract setup with `curl http://localhost:8000/ready`.
Staging (EC2) steps are in `DEPLOYMENT.md`. The `documents/` folder holds client
infrastructure and login details and is git-ignored; never commit it.

## Windows setup
Use Python 3.11 or newer:
```bat
py --list
py -3.11 -m venv .venv
.venv\Scripts\activate
python -m pip install --upgrade pip
pip install -e .
```
If your installed Python is a different version >=3.11, replace `-3.11` accordingly.

Put your PDF in `data\input_pdf.pdf`, then run:
```bat
sigcare-quality data\input_pdf.pdf --output output
```
If the command is not found:
```bat
python -m sigcare_quality.cli data\input_pdf.pdf --output output
```

Outputs:
```text
output/
├── cleaned_pages/page_001.png, page_002.png, ...
├── quality_report.json
└── quality_report.txt
```

`PASS` means no configured technical rule fired; it does not mean genuine. `REVIEW` means inspect the original. Starter thresholds need calibration on representative Sigcare samples.

## Running the tests
```bash
pip install -e ".[dev]"
python -m pytest -q
```
No AWS access is needed: Textract and Bedrock are stubbed and S3 is simulated.
The `tesseract` binary must be installed (it is in the Docker image).

## Template repository and feedback loop (optional)
Each prescription form layout is kept as a template. New layouts are learned
automatically (extraction rules plus Amazon Nova Lite or Pro), saved straight away and
their outputs flagged for review during a review window of 7 days or 20 feedbacks,
whichever comes first. Approved outputs come back from the application through
`POST /api/v1/feedback`: each feedback in the window retrains the new template from all
the window's feedback so far, and a month-end learning run uses them to read text and
handwriting better. Everything is kept
encrypted in the S3 location set aside for templates; templates and learned rules
contain no personal data. Off by default (`SIGCARE_TEMPLATES_ENABLED=false`,
`SIGCARE_FEEDBACK_ENABLED=false`). See `docs/TEMPLATES_AND_FEEDBACK.md` and, for the
application team, `docs/FEEDBACK_WEBHOOK.md`.
