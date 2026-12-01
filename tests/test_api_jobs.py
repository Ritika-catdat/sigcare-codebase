import json

import fitz
import pytest

from sigcare_quality import api, processing
from sigcare_quality.frontsheet import classify_frontsheet

FRONT_SHEET_TEXT = (
    "HMP Winchester\nSigma front sheet\nPatient name\nWing\nItems ordered\n"
    "MISSING(M)\nON-TO-FOLLOW\nEMAIL(E)\nAttached to each order sent"
)


def _make_pdf(path, pages):
    """pages: list of (body_text, footer_text or None)."""
    doc = fitz.open()
    for body, footer in pages:
        page = doc.new_page()
        page.insert_text((72, 100), body, fontsize=16)
        if footer:
            page.insert_text((72, page.rect.height - 40), footer, fontsize=10)
    doc.save(path)
    doc.close()


def test_classify_frontsheet():
    assert classify_frontsheet(FRONT_SHEET_TEXT)["likely_frontsheet"] is True
    assert classify_frontsheet("Patient name: Mr A\nDrug name Dose")["likely_frontsheet"] is False


def test_delivery_list_cover_page_is_a_front_sheet():
    delivery_list = ("AM\nSent On : 13/10/2026 Delivery on : 14/10/2026\n"
                     "Patient’s Surname ID number Number of meds\nAdam A1486FM 1\nBlack A4360DA 2")
    result = classify_frontsheet(delivery_list)
    assert result["likely_frontsheet"] is True
    assert {"sent_on", "delivery_on", "number_of_meds"} <= set(result["matched_indicators"])
    # As OCR actually read it: the grey table header was lost.
    ocr_read = "AM\n\nSent On : 13/10/2026\n\nDelivery on:\n\n14/10/2026\n\nte\n\n~Y\n\na\n\nNumber\n\nan"
    assert classify_frontsheet(ocr_read)["likely_frontsheet"] is True
    prescription = ("HMP Leicester\nPatient name: Mr Shamir Adam\nDate of birth: 30 Apr 1989\n"
                    "Prisoner number: A1486FM\nIN Possession Prescriptions\nDrug name Dose Script Notes")
    assert classify_frontsheet(prescription)["likely_frontsheet"] is False


def test_charging_sheet_cover_page_is_a_front_sheet():
    # OCR text as read from the two S22C scans.
    for text in ("»&\n\nSIG( AKt\n\nHMP CHARGING SHEET:\n\nURGENTS\n\nSITE DATE: }2.]Q\n\n"
                 "SERVICE USER NAME / HMP ID\n\na\n\nD. Whelan",
                 "SIG A\n\nHMP CHARGING SHEET:\n\nURGENTS\n\nSITE DATE\n\nIS ho\n\nSERVICE USER NAME / HMP ID"):
        assert classify_frontsheet(text)["likely_frontsheet"] is True


def test_page_two_after_a_misread_counter_joins_the_previous_prescription():
    # Document_261012_133403 pages 43-46 as read: 43 is complete ("1 of 1"); 44's counter
    # was misread as "10 of 10", so 45 ("2 of 2") joins 44, but 44 must not join 43.
    assert processing._group_pages([(1, 1), (10, 10), (2, 2), (9, 10)]) == [[0], [1, 2], [3]]
    # A complete prescription never takes another page.
    assert processing._group_pages([(1, 1), (2, 2)]) == [[0], [1]]
    # Unmarked pages are not guessed at: they stay on their own.
    assert processing._group_pages([(1, 1), (None, None)]) == [[0], [1]]


def test_remove_pages_and_split_keep_original_page_numbers(tmp_path):
    source = tmp_path / "in.pdf"
    _make_pdf(source, [
        ("front sheet", None),
        ("Patient name: A", "Page 1 of 2"),
        ("Patient name: A", "Page 2 of 2"),
        ("front sheet", None),
        ("Patient name: B", "Page 1 of 1"),
    ])
    filtered = tmp_path / "filtered.pdf"
    kept = processing.remove_pages(source, filtered, {1, 4})
    assert kept == [2, 3, 5]

    files, pages, report = processing.split_pdf(
        filtered, tmp_path / "split", original_pages=kept, stem="uploaded"
    )
    assert [f.name for f in files] == ["uploaded_prescription_001.pdf", "uploaded_prescription_002.pdf"]
    assert pages == [[2, 3], [5]]
    assert "Output 1: source pages 2, 3" in report


def test_process_job_removes_front_sheets_and_extracts(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "OUTPUT_ROOT", tmp_path)
    calls = []

    def fake_extract(pdf_path, prescription_number, job_id, original_pdf_location, prescription_location, **kwargs):
        calls.append(pdf_path.name)
        return {"flag_for_review": False, "review_reason": [], "file_name": pdf_path.name,
                "prescription_number": str(prescription_number),
                "original_pdf_location": original_pdf_location,
                "prescription_location": prescription_location}

    monkeypatch.setattr(processing, "extract_prescription_pdf", fake_extract)

    job_id = "a" * 32
    (tmp_path / job_id / "input").mkdir(parents=True)
    _make_pdf(tmp_path / job_id / "input" / "uploaded.pdf", [
        (FRONT_SHEET_TEXT, None),
        ("Patient name: A", "Page 1 of 2"),
        ("Patient name: A", "Page 2 of 2"),
        ("Patient name: B", "Page 1 of 1"),
    ])
    status = processing.JobStatus(tmp_path / job_id, job_id, "test.pdf")

    api._process_job(job_id, "test.pdf", 120, False, status)

    status_data = json.loads((tmp_path / job_id / "status.json").read_text(encoding="utf-8"))
    assert status_data["error"] is None, status_data["error"]
    result = json.loads((tmp_path / job_id / "result.json").read_text(encoding="utf-8"))
    assert result["frontsheet_detection"]["removed_pages"] == [1]
    assert result["frontsheet_detection"]["removal_performed"] is True
    assert [r["source_pages"] for r in result["results"]] == [[2, 3], [4]]
    assert [r["extraction_status"] for r in result["results"]] == ["EXTRACTED", "EXTRACTED"]
    assert sorted(calls) == ["uploaded_prescription_001.pdf", "uploaded_prescription_002.pdf"]
    assert (tmp_path / job_id / "processed" / "uploaded_prescription_001" / "prescription.json").is_file()
    second = result["results"][1]["prescription"]
    assert second["prescription_number"] == "2"
    assert second["original_pdf_location"] == f"{job_id}/input/uploaded.pdf"
    assert second["prescription_location"] == f"{job_id}/split_prescriptions/uploaded_prescription_002.pdf"


def test_extraction_failure_is_recorded_not_raised(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGCARE_TEXTRACT_STAGING_BUCKET", raising=False)
    monkeypatch.delenv("SIGCARE_S3_BUCKET", raising=False)
    pdf = tmp_path / "p.pdf"
    _make_pdf(pdf, [("Patient name: A", "Page 1 of 1")])
    result, status, error = processing.extract_one(pdf, 1, "b" * 32, "s3://b/orig.pdf", "s3://b/p.pdf")
    assert status == "ERROR"
    assert "SIGCARE_TEXTRACT_STAGING_BUCKET" in error
    # Same contract as a successful extraction, flagged with the reason.
    assert result["flag_for_review"] is True and error in [r["value"] for r in result["review_reason"]]
    assert (result["file_name"], result["prescription_number"]) == ("p.pdf", "1")
    assert result["prescription_location"] == "s3://b/p.pdf"


def test_oversized_pages_are_rendered_within_the_pixel_cap():
    from sigcare_quality.integrity import MAX_RENDER_PX, page_image
    doc = fitz.open()
    doc.new_page(width=5000, height=7000)   # ~70 x 97 inches
    doc.new_page()                           # A4-ish 595 x 842 points
    huge, normal = doc[0], doc[1]
    assert max(page_image(huge, 250).size) <= MAX_RENDER_PX
    # Normal pages keep their requested resolution.
    assert max(page_image(normal, 250).size) == round(842 * 250 / 72)
    doc.close()


def test_frontsheet_ocr_timeout_marks_page_for_review(tmp_path, monkeypatch):
    from sigcare_quality import frontsheet
    pdf = tmp_path / "in.pdf"
    _make_pdf(pdf, [("page one", None), ("page two", None), ("page three", None)])
    calls = iter(["text one", RuntimeError("Tesseract process timeout"), FRONT_SHEET_TEXT])

    def fake_ocr(image, ink=None):
        value = next(calls)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(frontsheet, "ocr_any_orientation", fake_ocr)
    monkeypatch.setattr(frontsheet, "OCR_WORKERS", 1)  # deterministic call order
    results = frontsheet.detect_frontsheets(pdf, tmp_path / "report.json")
    assert [r["source_page"] for r in results] == [1, 2, 3]
    assert results[1]["manual_review_required"] and "timeout" in results[1]["error"]
    assert results[2]["likely_frontsheet"] is True


def test_blank_pages_are_removed_before_splitting(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "OUTPUT_ROOT", tmp_path)
    monkeypatch.setattr(processing, "extract_prescription_pdf",
                        lambda pdf_path, prescription_number, job_id, original_pdf_location, prescription_location:
                        {"flag_for_review": False, "review_reason": []})
    job_id = "c" * 32
    (tmp_path / job_id / "input").mkdir(parents=True)
    pdf = tmp_path / job_id / "input" / "uploaded.pdf"
    doc = fitz.open()
    for body, footer in [("Patient name: A", "Page 1 of 1"), (None, None), ("Patient name: B", "Page 1 of 1")]:
        page = doc.new_page()
        if body:
            # Enough printed text to count as a real page.
            for i in range(25):
                page.insert_text((72, 100 + i * 24), f"{body} Drug name Paracetamol tablets line {i}", fontsize=14)
            page.insert_text((72, page.rect.height - 40), footer, fontsize=10)
    doc.save(pdf)
    doc.close()
    status = processing.JobStatus(tmp_path / job_id, job_id, "test.pdf")

    api._process_job(job_id, "test.pdf", 120, False, status)

    result = json.loads((tmp_path / job_id / "result.json").read_text(encoding="utf-8"))
    assert result["frontsheet_detection"]["blank_pages"] == [2]
    assert result["frontsheet_detection"]["removed_pages"] == [2]
    assert [r["source_pages"] for r in result["results"]] == [[1], [3]]


def test_page_with_little_ink_but_readable_words_is_not_blank():
    from sigcare_quality.frontsheet import is_blank
    assert is_blank("", 0.0005) is True
    assert is_blank("~ . ,", 0.001) is True                         # speckle / bleed-through noise
    assert is_blank("Please dispense 7 days", 0.001) is False      # a short note on its own page
    assert is_blank("", 0.05) is False                              # ink that OCR could not read
    # Scanned empty back page: no ink at all, but OCR reads the paper texture as words.
    assert is_blank("of Bis on\n\nse\n\naT hee\n\nBete Bamie See ss", 0.0) is True
    assert is_blank("Printed by Dr Naeema Choudhury Date: 12 Oct 2026", 0.00341) is False


# --------------------------------------------------------------------------- Textract fallback
# "HMP CHARGING SHEET: URGENTS" as Textract reads it. Tesseract returned only junk for this
# scanned page ("— ae dE > Sek. en hh aaa Feit) Roc"), so it was kept as prescription 1.
CHARGING_SHEET_TEXTRACT = (
    "Brook / Tinsley\nSIGCARE\nHMP CHARGING SHEET:\nURGENTS\nSITE DATE:\n13.10.26\n"
    "SERVICE USER NAME / HMP ID\nNO OF ITEMS\nM Adigun\n2\nB Lebghile\n1"
)
TESSERACT_JUNK = "—\n\nae\n\ndE >\n\nae\n\nSek. en\n\nhh aaa\n\nFeit)\n\n——\n\nRoc"


def _dark_page_pdf(path, pages):
    """pages: list of 'dark' (a scanned, inked page Tesseract cannot read) or a text body."""
    doc = fitz.open()
    for body in pages:
        page = doc.new_page()
        if body == "dark":
            page.draw_rect(fitz.Rect(60, 120, 540, 400), color=(0, 0, 0), fill=(0, 0, 0))
        else:
            for i in range(25):
                page.insert_text((72, 100 + i * 24), f"{body} Patient name Date of birth Drug name Dose tablets {i}",
                                 fontsize=14)
            page.insert_text((72, page.rect.height - 40), "Page 1 of 1", fontsize=10)
    doc.save(path)
    doc.close()


def test_unreadable_charging_sheet_is_read_by_textract_and_removed(tmp_path, monkeypatch):
    from sigcare_quality import frontsheet
    monkeypatch.setenv("SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK", "true")
    monkeypatch.setattr(frontsheet, "_textract_denied", False)
    pdf = tmp_path / "in.pdf"
    _dark_page_pdf(pdf, ["dark", "Patient A"])
    reads = iter([TESSERACT_JUNK, "Patient name A Date of birth Drug name Dose tablets"])
    monkeypatch.setattr(frontsheet, "ocr_any_orientation", lambda image, ink=None: next(reads))
    monkeypatch.setattr(frontsheet, "OCR_WORKERS", 1)
    asked = []
    monkeypatch.setattr(frontsheet, "textract_page_text", lambda image: asked.append(1) or CHARGING_SHEET_TEXTRACT)

    results = frontsheet.detect_frontsheets(pdf, tmp_path / "report.json")

    assert results[0]["likely_frontsheet"] is True and results[0]["ocr_engine"] == "Textract"
    assert "charging_sheet" in results[0]["matched_indicators"]
    # A page Tesseract reads well is never sent to Textract.
    assert results[1]["likely_frontsheet"] is False and results[1]["ocr_engine"] == "Tesseract"
    assert len(asked) == 1


def test_textract_fallback_is_skipped_for_blank_pages_and_when_switched_off(tmp_path, monkeypatch):
    from sigcare_quality import frontsheet
    monkeypatch.setattr(frontsheet, "_textract_denied", False)
    monkeypatch.setattr(frontsheet, "ocr_any_orientation", lambda image, ink=None: TESSERACT_JUNK)
    monkeypatch.setattr(frontsheet, "textract_page_text",
                        lambda image: pytest.fail("Textract must not be called"))
    pdf = tmp_path / "in.pdf"
    _dark_page_pdf(pdf, ["dark"])
    # Off (the conftest default): the junk read is kept, as before.
    assert frontsheet.detect_frontsheets(pdf, tmp_path / "r1.json")[0]["likely_frontsheet"] is False
    # On, but a blank page (no ink) is never sent.
    monkeypatch.setenv("SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK", "true")
    from PIL import Image
    white = Image.new("RGB", (600, 800), "white")
    assert frontsheet.read_page(white, frontsheet.ink_ratio(white)) == (TESSERACT_JUNK, "Tesseract")


def test_textract_access_denied_keeps_the_page_and_stops_asking(tmp_path, monkeypatch):
    from botocore.exceptions import ClientError
    from sigcare_quality import frontsheet
    monkeypatch.setenv("SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK", "true")
    monkeypatch.setattr(frontsheet, "_textract_denied", False)
    monkeypatch.setattr(frontsheet, "OCR_WORKERS", 1)
    monkeypatch.setattr(frontsheet, "ocr_any_orientation", lambda image, ink=None: TESSERACT_JUNK)
    asked = []

    def denied(image):
        asked.append(1)
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "DetectDocumentText")

    monkeypatch.setattr(frontsheet, "textract_page_text", denied)
    pdf = tmp_path / "in.pdf"
    _dark_page_pdf(pdf, ["dark", "dark"])
    results = frontsheet.detect_frontsheets(pdf, tmp_path / "report.json")
    assert [r["likely_frontsheet"] for r in results] == [False, False]
    assert [r["error"] for r in results] == [None, None]
    assert len(asked) == 1


def test_process_job_drops_unreadable_charging_sheet_from_the_output(tmp_path, monkeypatch):
    from sigcare_quality import frontsheet
    monkeypatch.setenv("SIGCARE_FRONTSHEET_TEXTRACT_FALLBACK", "true")
    monkeypatch.setattr(frontsheet, "_textract_denied", False)
    monkeypatch.setattr(api, "OUTPUT_ROOT", tmp_path)
    # Only the inked cover page reads as the charging sheet; any other page Textract sees reads as nothing.
    monkeypatch.setattr(frontsheet, "textract_page_text",
                        lambda image: CHARGING_SHEET_TEXTRACT if frontsheet.ink_ratio(image) > 0.1 else "")
    monkeypatch.setattr(processing, "extract_prescription_pdf",
                        lambda pdf_path, prescription_number, job_id, original_pdf_location,
                        prescription_location, **kwargs: {"flag_for_review": False, "review_reason": []})
    job_id = "d" * 32
    (tmp_path / job_id / "input").mkdir(parents=True)
    _dark_page_pdf(tmp_path / job_id / "input" / "uploaded.pdf", ["dark", "Patient A", "Patient B"])
    status = processing.JobStatus(tmp_path / job_id, job_id, "test.pdf")

    api._process_job(job_id, "test.pdf", 120, False, status)

    result = json.loads((tmp_path / job_id / "result.json").read_text(encoding="utf-8"))
    assert result["frontsheet_detection"]["removed_pages"] == [1]
    assert [r["source_pages"] for r in result["results"]] == [[2], [3]]
