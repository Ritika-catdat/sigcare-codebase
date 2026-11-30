
import io
import json
import logging
import os
import re
import threading
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import fitz
import numpy as np
import pytesseract
from PIL import Image

from .integrity import page_image

LOG = logging.getLogger(__name__)


# These are initial indicators, not definitive proof of a front sheet.
FRONTSHEET_PATTERNS = {
    "sigma_reference": re.compile(r"\bsigma\b", re.IGNORECASE),
    "patient_details": re.compile(
        r"\b(patient details|patient name|prisoner number|offender number)\b",
        re.IGNORECASE,
    ),
    "prescription_summary": re.compile(
        r"\b(prescription summary|medication summary|front sheet)\b",
        re.IGNORECASE,
    ),
}

DELIVERY_LIST_PATTERNS = {
    "sent_on": r"\bsent\s+on\b",
    "delivery_on": r"\bdelivery\s+on\b",
    "patient_surname": r"\bpatient\W{0,2}s?\s+surname\b",
    "id_number": r"\bid\s+number\b",
    "number_of_meds": r"\bnumber\s+of\s+meds?\b",
}

CHARGING_SHEET_PATTERNS = {
    "charging_sheet": r"\bcharging\s+sheet\b",
    "service_user_name": r"\bservice\s+user\s+name\b",
    "hmp_id": r"\bhmp\s+id\b",
    "site_date": r"\bsite\s+date\b",
    "urgents": r"\burgents\b",
}

# "HMP FOSSE WAY - HEADER SHEET": a handwritten list of what was sent to a houseblock.
HEADER_SHEET_PATTERNS = {
    "header_sheet": r"\bheader\s+sheet\b",
    "received_on_main_map": r"\breceived\s+on\s+main\b",
    "reconciled_on_houseblock": r"\breconciled\s+on\b",
    "houseblock": r"\bhouse\s*block\b",
    "tick_to_confirm_receipt": r"\btick\s+to\s+confirm\b",
    "to_be_delivered_on": r"\bto\s+be\s+delivered\b",
}

# "RECORD OF PRESCRIPTIONS SENT TO SIGCARE PHARMACY" fax cover sheet.
RECORD_SHEET_PATTERNS = {
    "record_of_prescriptions": r"\brecord\s+of\s+prescriptions\b",
    "cover_sheet_no": r"\bcover\s+sheet\b",
    "date_faxed": r"\b(?:date|time)\s+faxed\b",
    "required_date": r"\brequired\s+date\b",
    "total_no_of_scripts": r"\btotal\s+no\.?\s+of\b",
    "disclaimer": r"\bdisclaimer\b",
}

# A printed patient list: "Client ID | Patient | Drug | Possession Type".
PATIENT_LIST_PATTERNS = {
    "client_id": r"\bclient\s+id\b",
    "possession_type": r"\bpossession\s+type\b",
}

# Words of an upright, readable page. A page scanned sideways or upside down gives
# Tesseract almost none of these, so it is read again turned the other ways.
# Only words of three letters or more: garbage from upside-down text is full of
# short "words" such as "of" and "to".
READABLE_WORDS = {
    "the", "and", "for", "date", "name", "patient", "drug", "dose",
    "page", "sheet", "tablets", "tablet", "possession", "prescriptions", "prescription",
    "signed", "printed", "number", "total", "received", "notes", "quantity", "hmp", "sent",
    "items", "birth", "prisoner", "confidential", "start", "days", "medication",
}
READABLE_MIN = 4


def readable_score(text):
    return sum(w in READABLE_WORDS for w in re.findall(r"[a-z]+", (text or "").lower()))


# Tesseract processes run in parallel, one page each (pair with OMP_THREAD_LIMIT=1).
OCR_WORKERS = max(1, int(os.getenv("SIGCARE_OCR_WORKERS", "3")))
# A normal page takes a few seconds; a page that takes longer than this is
# recorded as an OCR error (manual review) instead of stalling the whole file.
OCR_TIMEOUT_SECONDS = int(os.getenv("SIGCARE_OCR_TIMEOUT_SECONDS", "90"))


# A blank page (or the empty back of a sheet) has almost no dark pixels and no readable
# words. Both must hold, so a page with only a short handwritten note is kept.
BLANK_INK_RATIO = float(os.getenv("SIGCARE_BLANK_INK_RATIO", "0.01"))
BLANK_MAX_WORDS = 3
# Scanner edges and punch holes sit in the outer margin, so it is not counted as ink.
BLANK_MARGIN = 0.04
# Below this there is no ink at all; Tesseract still "reads" the paper texture of an
# empty scanned back page as junk words ("Bis", "hee"), so the word count is ignored.
BLANK_NO_INK = 0.0005


def ink_ratio(image):
    """Fraction of dark pixels inside the page margins."""
    gray = np.asarray(image.convert("L").reduce(4))
    h, w = gray.shape
    mh, mw = int(h * BLANK_MARGIN), int(w * BLANK_MARGIN)
    inner = gray[mh:h - mh, mw:w - mw]
    return float((inner < 128).mean()) if inner.size else 0.0


def is_blank(text, ink):
    if ink < BLANK_NO_INK:
        return True
    words = re.findall(r"[A-Za-z]{3,}", text or "")
    return ink < BLANK_INK_RATIO and len(words) < BLANK_MAX_WORDS


def ocr_image(image):
    """Run local Tesseract OCR on a page image, bounded by OCR_TIMEOUT_SECONDS."""
    return pytesseract.image_to_string(
        image,
        config="--psm 11",
        timeout=OCR_TIMEOUT_SECONDS,
    ).strip()


def ocr_any_orientation(image, ink=None):
    """OCR text of the page turned the right way up.

    Cover sheets are often scanned sideways, and Tesseract reads nothing useful from
    sideways or upside-down text, so such a sheet was kept as a prescription. When the
    upright read has too few ordinary words the page is read turned 90, 180 and 270
    degrees, and the best read is kept. A page with no ink at all (the blank back of a
    sheet) is not read again. A page with a little ink is: one sideways printed line (a
    prisoner number and a drug above a handwritten note) must not be taken for a blank page.
    A turned read that times out ends the retries; the reads so far are kept.
    """
    text = ocr_image(image)
    best = (readable_score(text), text)
    if best[0] >= READABLE_MIN or (ink is not None and ink < BLANK_NO_INK):
        return text
    for turn in (Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_270, Image.Transpose.ROTATE_180):
        try:
            turned = ocr_image(image.transpose(turn))
        except RuntimeError:
            break
        score = readable_score(turned)
        if score > best[0]:
            best = (score, turned)
        if score >= READABLE_MIN:
            break
    return best[1]


# Some scanned cover pages (an "HMP CHARGING SHEET: URGENTS" filled in by hand) come
# back from Tesseract as junk in every orientation, so no cover-page rule can match and
# the page went on to extraction as a prescription. Such a page, unreadable to
# Tesseract but not blank, is read once more by Textract (DetectDocumentText on the
# rendered page: synchronous, nothing staged in S3) and classified on that text.
# Needs textract:DetectDocumentText on the instance role; without it the page is kept,
# as before, and an error is logged once.
TEXTRACT_MAX_EDGE = 4000          # px; well inside Textract's 10,000 px / 10 MB limits
_textract_lock = threading.Lock()
_textract_client = None
_textract_denied = False


def textract_fallback_enabled():
    return os.getenv("SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK", "true").strip().lower() == "true"


def textract_page_text(image):
    """Text lines Textract reads on one rendered page image."""
    global _textract_client
    with _textract_lock:
        if _textract_client is None:
            import boto3
            from botocore.config import Config as BotoConfig
            _textract_client = boto3.client(
                "textract", region_name=os.getenv("AWS_REGION") or None,
                config=BotoConfig(retries={"mode": "adaptive", "max_attempts": 5},
                                  connect_timeout=5, read_timeout=60))
        client = _textract_client
    gray = image.convert("L")
    if max(gray.size) > TEXTRACT_MAX_EDGE:
        gray.thumbnail((TEXTRACT_MAX_EDGE, TEXTRACT_MAX_EDGE))
    buffer = io.BytesIO()
    gray.save(buffer, format="JPEG", quality=85)
    response = client.detect_document_text(Document={"Bytes": buffer.getvalue()})
    return "\n".join(b.get("Text", "") for b in response.get("Blocks", []) if b.get("BlockType") == "LINE")


def read_page(image, ink=None):
    """(text, engine) for one page: Tesseract, or Textract when Tesseract read nothing usable."""
    global _textract_denied
    text = ocr_any_orientation(image, ink)
    if (not textract_fallback_enabled() or _textract_denied
            or readable_score(text) >= READABLE_MIN
            or ink is None or is_blank(text, ink)
            or classify_frontsheet(text)["likely_frontsheet"]):
        return text, "Tesseract"
    try:
        fallback = textract_page_text(image)
    except Exception as exc:
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
        if code == "AccessDeniedException":
            _textract_denied = True
            LOG.error("Front-sheet check: Textract fallback disabled, the role lacks "
                      "textract:DetectDocumentText. Unreadable cover pages are kept.")
        else:
            LOG.warning("Front-sheet check: Textract fallback failed (%s: %s); keeping the Tesseract read",
                        type(exc).__name__, exc)
        return text, "Tesseract"
    if classify_frontsheet(fallback)["likely_frontsheet"] or readable_score(fallback) > readable_score(text):
        return fallback, "Textract"
    return text, "Tesseract"


def extract_page_text(page, dpi=250):
    """Run local Tesseract OCR on a rendered PDF page."""
    return ocr_image(page_image(page, dpi))



def classify_frontsheet(text):
    """Identify likely Sigma front sheets using distinctive OCR text."""
    normalized = re.sub(r"\s+", " ", text).strip().lower()

    matches = []

    # Strong indicator: the explicit Sigma front-sheet heading.
    if re.search(r"\bsigma[\s._-]+front[\s._-]+sheet\b", normalized):
        matches.append("sigma_front_sheet_heading")

    # Supporting indicators commonly present on Sigma sheets.
    if re.search(r"\bitems?\s+ordered\b", normalized):
        matches.append("items_ordered")

    if re.search(r"\bmissing\s*\(?\s*m\s*\)?", normalized):
        matches.append("missing_m")

    if re.search(r"on[\s-]*to[\s-]*follow", normalized):
        matches.append("on_to_follow")

    if re.search(r"\bemail\s*\(?\s*e\s*\)?", normalized):
        matches.append("email")

    if re.search(
        r"attached to each order sent|cd envelopes",
        normalized,
    ):
        matches.append("attachment_instruction")

    # Require the distinctive heading plus supporting evidence,
    # or several supporting indicators if OCR misses the heading.
    heading_found = "sigma_front_sheet_heading" in matches
    supporting_count = len(matches) - int(heading_found)

    # The other cover page in use: a delivery list ("AM / Sent On / Delivery on" over a
    # "Patient's Surname | ID number | Number of meds" table). A prescription has none
    # of these labels. OCR often misses the grey table header, so "Sent On" with
    # "Delivery on" is enough on its own.
    delivery_list = [name for name, pattern in DELIVERY_LIST_PATTERNS.items()
                     if re.search(pattern, normalized)]
    matches.extend(delivery_list)

    # A third cover page: "HMP CHARGING SHEET: URGENTS" listing "SERVICE USER NAME / HMP ID".
    charging_sheet = [name for name, pattern in CHARGING_SHEET_PATTERNS.items()
                      if re.search(pattern, normalized)]
    matches.extend(charging_sheet)

    # Houseblock header sheets, fax cover sheets and printed patient lists. A prescription
    # has none of these labels, so two of them are enough.
    other_sheets = [[name for name, pattern in patterns.items() if re.search(pattern, normalized)]
                    for patterns in (HEADER_SHEET_PATTERNS, RECORD_SHEET_PATTERNS, PATIENT_LIST_PATTERNS)]
    for found in other_sheets:
        matches.extend(found)

    likely_frontsheet = (
        heading_found and supporting_count >= 1
    ) or (
        not heading_found and supporting_count >= 4
    ) or len(delivery_list) >= 3 or {"sent_on", "delivery_on"} <= set(delivery_list) or (
        "charging_sheet" in charging_sheet and len(charging_sheet) >= 2
    ) or len(charging_sheet) >= 3 or any(len(found) >= 2 for found in other_sheets)

    return {
        "likely_frontsheet": likely_frontsheet,
        "matched_indicators": matches,
        "manual_review_required": not likely_frontsheet,
    }



def detect_frontsheets(input_pdf, output_json, dpi=250):
    """Report possible front sheets without changing the source PDF."""
    input_path = Path(input_pdf)
    output_path = Path(output_json)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    results = []

    def collect(index, future, ink):
        try:
            text, engine = future.result()
            results.append({
                "source_page": index + 1,
                "ocr_text": text,
                "ocr_engine": engine,
                **classify_frontsheet(text),
                "ink_ratio": None if ink is None else round(ink, 5),
                "likely_blank": ink is not None and is_blank(text, ink),
                "error": None,
            })
        except Exception as exc:
            results.append({
                "source_page": index + 1,
                "ocr_text": "",
                "ocr_engine": "Tesseract",
                "likely_frontsheet": False,
                "matched_indicators": [],
                "manual_review_required": True,
                "ink_ratio": None if ink is None else round(ink, 5),
                "likely_blank": False,
                "error": f"{type(exc).__name__}: {exc}",
            })

    # PyMuPDF is not thread-safe, so pages are rendered here one at a time and
    # only the Tesseract calls run in parallel. A small window of rendered pages
    # keeps memory bounded on long documents.
    pending = deque()
    with fitz.open(input_path) as document, ThreadPoolExecutor(
        max_workers=OCR_WORKERS, thread_name_prefix="sigcare-ocr"
    ) as pool:
        for index, page in enumerate(document):
            ink = None
            try:
                image = page_image(page, dpi)
                ink = ink_ratio(image)
                future = pool.submit(read_page, image, ink)
            except Exception as exc:
                future = Future()
                future.set_exception(exc)
            pending.append((index, future, ink))
            if len(pending) >= OCR_WORKERS * 2:
                collect(*pending.popleft())
        while pending:
            collect(*pending.popleft())

    output_path.write_text(
        json.dumps(results, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    return results
