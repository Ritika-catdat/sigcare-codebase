"""Document processing shared by the HTTP API and the S3 watcher.

Pipeline: front-sheet detection and removal -> prescription splitting ->
quality assessment and OCR-oriented cleanup -> AWS Textract structured extraction.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

import fitz
from PIL import Image
import pytesseract

# Keep using the user's existing quality + cleanup implementation.
from .pipeline import run_quality_pipeline
from .frontsheet import detect_frontsheets, ocr_image
from .integrity import page_image
from .observability import emit_metric, emit_metrics, submit_with_context
from .monochrome import monochrome_copy
from .textract_integration import extract_prescription_pdf, prescription_source
from prescription_ocr.coordinates import with_coordinates
from prescription_ocr.output_contract import failed_output
from prescription_ocr.templates import get_engine

# Textract jobs are mostly waiting on AWS, so several prescriptions run in parallel.
TEXTRACT_CONCURRENCY = int(os.getenv("SIGCARE_TEXTRACT_CONCURRENCY", "4"))

LOG = logging.getLogger(__name__)


# ------------------------- Splitting logic -------------------------

def _find_page_marker(text: str) -> tuple[int | None, int | None]:
    """Find counters such as 'Page 1 of 2', '1 of 2', or 'Page 1/2'."""
    text = text.lower().replace("|", "1")
    pattern = r"(?:page\s*)?(\d{1,3})\s*(?:of|/)\s*(\d{1,3})"
    for match in reversed(list(re.finditer(pattern, text))):
        current, total = int(match.group(1)), int(match.group(2))
        if 1 <= current <= total <= 200:
            return current, total
    # OCR reads a small "1" as "l" or "i": "Page lofi" is "Page 1 of 1". Only trusted
    # right after the word "page", where no ordinary word would be read as a counter.
    for match in reversed(list(re.finditer(COUNTER_LOOKALIKE, text))):
        current, total = (int(g.translate(COUNTER_DIGITS)) for g in match.groups())
        if 1 <= current <= total <= 200:
            return current, total
    return None, None


COUNTER_LOOKALIKE = r"\bpage\s*([\dli!]{1,3})\s*(?:of|o[fl1i])\s*([\dli!]{1,3})\b"
COUNTER_DIGITS = str.maketrans("li!", "111")


def _footer_text(page: fitz.Page) -> str:
    rect = page.rect
    footer = fitz.Rect(
        rect.x0,
        rect.y0 + rect.height * 0.78,
        rect.x1,
        rect.y1,
    )
    return page.get_text("text", clip=footer, sort=True)


def _ocr_page_for_marker(page: fitz.Page, include_upright: bool = True) -> str:
    image = page_image(page, 250)
    if image.width < 1600:
        scale = 1600 / image.width
        image = image.resize((int(image.width * scale), int(image.height * scale)))

    orientations = [
        image.transpose(Image.Transpose.ROTATE_90),
        image.transpose(Image.Transpose.ROTATE_180),
        image.transpose(Image.Transpose.ROTATE_270),
    ]
    if include_upright:
        orientations.insert(0, image)

    for orientation in orientations:
        try:
            text = ocr_image(orientation)
        except RuntimeError as exc:
            # Timed out: the other orientations of the same page would too.
            LOG.warning("Page-counter OCR stopped on page %d: %s", page.number + 1, exc)
            return ""
        if _find_page_marker(text)[0] is not None:
            return text
    return ""


def _get_marker(page: fitz.Page, ocr_text: str | None = None) -> tuple[int | None, int | None]:
    # Prefer the footer, then the selectable text layer, then OCR text already
    # produced by front-sheet detection, then fresh OCR of rotated renders.
    text = _footer_text(page)
    marker = _find_page_marker(text)
    if marker[0] is not None:
        return marker

    marker = _find_page_marker(page.get_text("text", sort=True))
    if marker[0] is not None:
        return marker

    if ocr_text:
        marker = _find_page_marker(ocr_text)
        if marker[0] is not None:
            return marker

    try:
        # The upright render was already OCR'd when ocr_text is supplied.
        return _find_page_marker(
            _ocr_page_for_marker(page, include_upright=ocr_text is None)
        )
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "Tesseract OCR is required because page counters were not found in PDF text. "
            "Install the Tesseract system application and the pytesseract Python package."
        ) from exc


# Digits OCR often reads as letters: "A5595AL" as "ASS95AL".
DIGIT_LOOKALIKES = str.maketrans("OoIlSsBZz", "001155822")
PRISONER_NUMBER = re.compile(r"\b[A-Z][0-9OoIlSsBZz]{4}[A-Z]{2}\b")


def _prisoner_numbers(text: str | None) -> set[str]:
    """Prisoner numbers printed on a page ("A5595AL"), with look-alike letters in the
    digit positions read as the digits. A word made only of letters is not a number."""
    found = set()
    for match in PRISONER_NUMBER.finditer(text or ""):
        value = match.group()
        digits = value[1:5]
        if any(ch.isdigit() for ch in digits):
            found.add(value[0] + digits.translate(DIGIT_LOOKALIKES) + value[5:])
    return found


PATIENT_NAME = re.compile(r"patient[ \t]*name[ \t]*[:;.]?[ \t]*([^\n]*)", re.IGNORECASE)
NAME_END = re.compile(r"(?i)\b(?:date|dob|d\.o\.b|prisoner|nomis|nhs|born)\b|\d|[,|]")
TITLES = {"mr", "mrs", "miss", "ms", "mx", "dr", "master"}
# Two readings of one name score 0.8 and above even with OCR misreads; two patients' names
# (Tanya Hoskin / Soraya Hatim) about 0.5.
SAME_NAME_RATIO = 0.7


def _patient_name(text: str | None) -> str | None:
    """The patient name printed after "Patient name:", lower case without the title."""
    for match in PATIENT_NAME.finditer(text or ""):
        value = NAME_END.split(match.group(1))[0]
        words = [w for w in re.findall(r"[a-z]+", value.lower()) if w not in TITLES]
        if len(words) >= 2 and all(len(w) >= 2 for w in words[:2]):
            return " ".join(words[:4])
    return None


def _patient(text: str | None) -> set[str]:
    """What identifies the patient on a page: prisoner numbers and the name ("name:...")."""
    name = _patient_name(text)
    return _prisoner_numbers(text) | ({f"name:{name}"} if name else set())


def _same_patient(first: set[str], other: set[str]) -> bool:
    """False only when both pages show the patient's prisoner number, or both the name,
    and they do not match.

    Numbers differing in one or two characters, and names that read nearly the same, count
    as the same (an OCR misread), so a real two-page prescription is never cut in two.
    """
    numbers = [{v for v in side if not v.startswith("name:")} for side in (first, other)]
    names = [{v[5:] for v in side if v.startswith("name:")} for side in (first, other)]
    if all(numbers) and not any(
        sum(a != b for a, b in zip(x, y)) <= 2 for x in numbers[0] for y in numbers[1]
    ):
        return False
    if all(names) and not any(
        SequenceMatcher(None, x, y).ratio() >= SAME_NAME_RATIO for x in names[0] for y in names[1]
    ):
        return False
    return True


def _complete(group: list[int], markers: list[tuple[int | None, int | None]]) -> bool:
    """True when the group starts at 'Page 1 of N' and already has its N pages."""
    current, total = markers[group[0]]
    return current == 1 and total is not None and len(group) >= total


def _group_pages(
    markers: list[tuple[int | None, int | None]],
    patients: list[set[str]] | None = None,
) -> list[list[int]]:
    """Group pages by page-of-total counters; indices are zero-based.

    patients holds the prisoner numbers and patient name read on each page (_patient). A
    page showing another patient's number or name never continues a prescription, whatever
    its counter was read as: a misread "Page 1 of 1" must not join two patients' prescriptions.
    """
    patients = patients or [set() for _ in markers]
    groups: list[list[int]] = []
    i = 0
    count = len(markers)

    while i < count:
        current, total = markers[i]
        if current == 1 and total is not None and total > 1:
            group = [i]
            expected = 2
            j = i + 1
            while j < count and expected <= total:
                next_current, next_total = markers[j]
                if next_current == 1:
                    break
                if next_current is not None and (
                    next_current != expected or next_total != total
                ):
                    break
                if not _same_patient(patients[i], patients[j]):
                    break
                # If the next page has no counter, keep it as a likely continuation.
                group.append(j)
                expected += 1
                j += 1
            groups.append(group)
            i = j
        elif (current is not None and current > 1 and groups
              and current == len(groups[-1]) + 1 and not _complete(groups[-1], markers)
              and _same_patient(patients[groups[-1][0]], patients[i])):
            # "Page 2 of 2" is never the first page of a prescription. It gets here when
            # the counter on the page before was misread ("10 of 10"), so it joins that
            # prescription - only as its next page, and never one already complete.
            groups[-1].append(i)
            i += 1
        else:
            # Unmarked pages remain single-page prescriptions unless consumed as
            # an expected continuation by the preceding group.
            groups.append([i])
            i += 1

    return groups


def split_pdf(
    input_pdf: Path,
    split_dir: Path,
    ocr_text_by_page: list[str] | None = None,
    original_pages: list[int] | None = None,
    stem: str | None = None,
) -> tuple[list[Path], list[list[int]], list[str]]:
    """Split into separate PDFs and write split_report.txt.

    original_pages maps each page of input_pdf to its 1-based page number in the
    source PDF (front sheets may have been removed). Returns the output files,
    the original page numbers in each output, and the report lines.
    """
    split_dir.mkdir(parents=True, exist_ok=True)
    split_report: list[str] = []
    outputs: list[Path] = []
    output_pages: list[list[int]] = []
    stem = stem or input_pdf.stem

    with fitz.open(input_pdf) as source:
        if source.needs_pass:
            raise ValueError("Password-protected PDFs are not supported.")
        if source.page_count == 0:
            raise ValueError("The PDF contains no pages.")

        original_pages = original_pages or list(range(1, source.page_count + 1))
        markers: list[tuple[int | None, int | None]] = []
        patients: list[set[str]] = []
        for page_index, page in enumerate(source):
            ocr_text = ocr_text_by_page[page_index] if ocr_text_by_page else None
            marker = _get_marker(page, ocr_text)
            markers.append(marker)
            patients.append(_patient(page.get_text("text") + "\n" + (ocr_text or "")))
            if marker[0] is None:
                split_report.append(
                    f"Source page {original_pages[page_index]}: No marker detected"
                )
            else:
                split_report.append(
                    f"Source page {original_pages[page_index]}: Page {marker[0]} of {marker[1]}"
                )

        groups = _group_pages(markers, patients)
        for number, indices in enumerate(groups, start=1):
            target = fitz.open()
            try:
                for index in indices:
                    target.insert_pdf(source, from_page=index, to_page=index)
                target_path = split_dir / f"{stem}_prescription_{number:03d}.pdf"
                target.save(target_path, garbage=4, deflate=True)
                outputs.append(target_path)
            finally:
                target.close()
            pages = [original_pages[i] for i in indices]
            output_pages.append(pages)
            split_report.append(
                f"Output {number}: source pages " + ", ".join(str(p) for p in pages)
            )

    (split_dir / "split_report.txt").write_text("\n".join(split_report), encoding="utf-8")
    return outputs, output_pages, split_report


def remove_pages(input_pdf: Path, output_pdf: Path, drop_pages: set[int]) -> list[int]:
    """Write a copy of input_pdf without drop_pages (1-based); return kept page numbers."""
    with fitz.open(input_pdf) as source:
        kept = [n for n in range(1, source.page_count + 1) if n not in drop_pages]
        if kept:
            target = fitz.open()
            try:
                for n in kept:
                    target.insert_pdf(source, from_page=n - 1, to_page=n - 1)
                target.save(output_pdf, garbage=4, deflate=True)
            finally:
                target.close()
    return kept


# --------------------------- Job processing ---------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, value: Any) -> None:
    """Write JSON atomically so pollers never read a half-written file."""
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


class JobStatus:
    """status.json inside a job directory, updated as the job moves through stages."""

    def __init__(self, job_dir: Path, job_id: str, source_file_name: str):
        self.path = job_dir / "status.json"
        self.data: dict[str, Any] = {
            "job_id": job_id,
            "status": "QUEUED",
            "stage": None,
            "progress": None,
            "source_file_name": source_file_name,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "error": None,
        }
        self.save()

    def save(self) -> None:
        self.data["updated_at"] = now_iso()
        write_json(self.path, self.data)

    def update(self, **fields: Any) -> None:
        self.data.update(fields)
        self.save()


def extract_one(
    split_file: Path,
    number: int,
    job_id: str,
    original_pdf_location: str = "",
    prescription_location: str = "",
    textract_file: Path | None = None,
) -> tuple[dict[str, Any], str, str | None]:
    """Run Textract for one prescription; never raises so other results survive.

    textract_file is the file sent to Textract when it differs from the split PDF
    (a black-and-white copy of a tinted prescription)."""
    try:
        result = extract_prescription_pdf(
            pdf_path=split_file,
            prescription_number=number,
            job_id=job_id,
            original_pdf_location=original_pdf_location,
            prescription_location=prescription_location,
            textract_pdf=textract_file,
        )
        status = "REVIEW_REQUIRED" if result.get("flag_for_review") else "EXTRACTED"
        return result, status, None
    except Exception as exc:
        LOG.exception("Textract extraction failed for %s", split_file.name,
                      extra={"prescription_number": number})
        emit_metric("TextractFailures")
        error = f"{type(exc).__name__}: {exc}"
        source = prescription_source(split_file, number, job_id,
                                     original_pdf_location, prescription_location)
        return with_coordinates(failed_output(source, [
            "Structured extraction failed; manual review is required.",
            error,
        ])), "ERROR", error


def _template_details(job_id: str, number: int) -> dict[str, Any]:
    """extraction_id and template details beside a prescription (template repository on only).

    The extraction_id is what the application team sends back with the approved
    record; template details are kept out of the prescription contract itself."""
    engine = get_engine()
    if engine is None:
        return {}
    extraction_id = prescription_source(Path("x.pdf"), number, job_id)["prescription_id"]
    try:
        snapshot = engine.store.get(f"EXTRACTION#{extraction_id}", "SNAPSHOT") or {}
    except Exception:
        LOG.exception("Could not read template details for %s", extraction_id)
        snapshot = {}
    return {"extraction_id": extraction_id, "template": snapshot.get("template_meta")}


def process_document(
    input_pdf: Path,
    job_dir: Path,
    job_id: str,
    source_file_name: str,
    status: JobStatus,
    dpi: int = 220,
    create_cleanup: bool = True,
    split_stem: str = "uploaded",
    path_base: Path | None = None,
    original_pdf_location: str = "",
    artifact_location: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Run the full pipeline on input_pdf, writing every artifact under job_dir.

    The source PDF is never modified. Artifact paths in the result are relative
    to path_base (default: the parent of job_dir). Writes job_dir/result.json and
    returns the same dict; raises if a non-recoverable stage fails.

    original_pdf_location and artifact_location (relative path -> final location,
    e.g. an s3:// URI) fill the links in each prescription's JSON.
    """
    path_base = path_base or job_dir.parent
    artifact_location = artifact_location or (lambda relative_path: relative_path)
    split_dir = job_dir / "split_prescriptions"
    processed_dir = job_dir / "processed"
    frontsheet_dir = job_dir / "frontsheet_reports"
    started = time.monotonic()

    def relative(path: Path) -> str:
        return path.relative_to(path_base).as_posix()

    with fitz.open(input_pdf) as doc:
        if doc.needs_pass:
            raise ValueError("Password-protected PDFs are not supported.")
        source_page_count = doc.page_count
        if source_page_count < 1:
            raise ValueError("The PDF contains no pages.")

    # Stage 1: identify front sheets in the original PDF. The OCR text is reused
    # for page-counter detection so each page is only OCR'd once.
    status.update(status="RUNNING", stage="FRONTSHEET", progress=None)
    stage_start = time.monotonic()
    frontsheet_report_path = frontsheet_dir / "frontsheet_report.json"
    frontsheet_results = detect_frontsheets(
        input_pdf=input_pdf,
        output_json=frontsheet_report_path,
        dpi=250,
    )
    likely_frontsheet_pages = [
        item["source_page"]
        for item in frontsheet_results
        if item.get("likely_frontsheet") is True
    ]
    blank_pages = [
        item["source_page"]
        for item in frontsheet_results
        if item.get("likely_blank") is True and item.get("likely_frontsheet") is not True
    ]
    removed_pages = sorted(set(likely_frontsheet_pages) | set(blank_pages))
    manual_review_pages = [
        item["source_page"]
        for item in frontsheet_results
        if item.get("manual_review_required") is True
    ]
    LOG.info(
        "[%s] front-sheet detection: %d pages, front sheets %s, blank pages %s (%.1fs)",
        job_id, len(frontsheet_results), likely_frontsheet_pages, blank_pages,
        time.monotonic() - stage_start,
        extra={"stage": "FRONTSHEET", "duration_s": round(time.monotonic() - stage_start, 1),
               "pages": len(frontsheet_results)},
    )

    # Stage 2: remove front sheets and blank pages, then split the remaining pages.
    status.update(stage="SPLITTING")
    stage_start = time.monotonic()
    prescriptions_pdf = split_dir.parent / "frontsheets_removed.pdf"
    kept_pages = remove_pages(input_pdf, prescriptions_pdf, set(removed_pages))
    ocr_text = {item["source_page"]: item.get("ocr_text") or "" for item in frontsheet_results}

    if kept_pages:
        split_files, split_pages, _ = split_pdf(
            prescriptions_pdf,
            split_dir,
            ocr_text_by_page=[ocr_text.get(n, "") for n in kept_pages],
            original_pages=kept_pages,
            stem=split_stem,
        )
    else:
        split_dir.mkdir(parents=True, exist_ok=True)
        (split_dir / "split_report.txt").write_text(
            "All pages were detected as front sheets or blank; nothing to split.", encoding="utf-8"
        )
        split_files, split_pages = [], []
    LOG.info(
        "[%s] split into %d prescriptions (%.1fs)",
        job_id, len(split_files), time.monotonic() - stage_start,
        extra={"stage": "SPLITTING", "duration_s": round(time.monotonic() - stage_start, 1),
               "prescriptions": len(split_files)},
    )

    # Stages 3 and 4 overlap: Textract only needs the split PDFs, so its jobs
    # (mostly waiting on AWS) run in background threads while quality and
    # cleanup use the CPU here.
    stage_start = time.monotonic()
    # Prescriptions on coloured paper go to Textract as a black-and-white copy (made here,
    # before the threads start: PyMuPDF is not thread-safe). Outputs keep the original name.
    textract_files = []
    for split_file in split_files:
        try:
            textract_files.append(monochrome_copy(split_file, split_dir.parent / "monochrome") or split_file)
        except Exception:
            LOG.exception("Black-and-white conversion failed for %s; using the original", split_file.name)
            textract_files.append(split_file)
    extractions: dict[int, tuple[dict[str, Any], str, str | None]] = {}
    quality_reports: list[dict[str, Any]] = []
    with ThreadPoolExecutor(
        max_workers=max(1, TEXTRACT_CONCURRENCY),
        thread_name_prefix="sigcare-textract",
    ) as pool:
        futures = {
            # Keep the job's log context (job_id, source_key) in the Textract threads.
            submit_with_context(pool, extract_one, split_file, number, job_id,
                                original_pdf_location,
                                artifact_location(relative(split_file)),
                                textract_files[number - 1]): number
            for number, split_file in enumerate(split_files, start=1)
        }

        # Stage 3: quality assessment and cleanup (CPU bound, sequential).
        for number, split_file in enumerate(split_files, start=1):
            status.update(stage="QUALITY", progress=f"{number}/{len(split_files)}")
            output_dir = processed_dir / split_file.stem
            output_dir.mkdir(parents=True, exist_ok=True)
            quality_reports.append(run_quality_pipeline(
                input_pdf=split_file,
                output_dir=output_dir,
                dpi=dpi,
                create_cleanup=create_cleanup,
            ))
        LOG.info("[%s] quality + cleanup done (%.1fs)", job_id, time.monotonic() - stage_start,
                 extra={"stage": "QUALITY",
                        "duration_s": round(time.monotonic() - stage_start, 1)})

        # Stage 4: collect the Textract results.
        done = sum(future.done() for future in futures)
        if split_files:
            status.update(stage="TEXTRACT", progress=f"{done}/{len(split_files)}")
        for future in as_completed(futures):
            extractions[futures[future]] = future.result()
            status.update(progress=f"{len(extractions)}/{len(split_files)}")
    LOG.info("[%s] Textract extraction done (%.1fs since quality started)",
             job_id, time.monotonic() - stage_start,
             extra={"stage": "TEXTRACT", "duration_s": round(time.monotonic() - stage_start, 1)})

    results: list[dict[str, Any]] = []
    for number, split_file in enumerate(split_files, start=1):
        output_dir = processed_dir / split_file.stem
        report = quality_reports[number - 1]
        prescription, extraction_status, extraction_error = extractions[number]

        # The prescription in the downstream contract; the full quality report
        # stays in quality_report.json rather than being repeated here.
        prescription_json_path = output_dir / "prescription.json"
        write_json(prescription_json_path, prescription)

        results.append({
            "prescription_number": number,
            "source_pages": split_pages[number - 1],
            "quality_status": report.get("overall_status", "UNKNOWN"),
            "quality_report_json": relative(output_dir / "quality_report.json"),
            "cleaned_pages_directory": (
                relative(output_dir / "cleaned_pages") if create_cleanup else None
            ),
            "extraction_status": extraction_status,
            "extraction_error": extraction_error,
            "prescription_json": relative(prescription_json_path),
            "prescription": prescription,
            **_template_details(job_id, number),
        })

    overall_status = (
        "COMPLETED_WITH_REVIEW"
        if any(
            r["quality_status"] != "PASS" or r["extraction_status"] != "EXTRACTED"
            for r in results
        )
        else "COMPLETED"
    )
    response = {
        "job_id": job_id,
        "status": overall_status,
        "source_file_name": source_file_name,
        "source_page_count": source_page_count,
        "prescriptions_created": len(split_files),
        "prescriptions_processed": len(results),
        "processing_seconds": round(time.monotonic() - started, 1),
        "split_report": relative(split_dir / "split_report.txt"),
        "frontsheet_report": relative(frontsheet_report_path),
        "frontsheet_detection": {
            "pages_scanned": len(frontsheet_results),
            "likely_frontsheet_pages": likely_frontsheet_pages,
            "blank_pages": blank_pages,
            "manual_review_pages": manual_review_pages,
            "removal_performed": bool(removed_pages),
            "removed_pages": removed_pages,
        },
        "results": results,
        "note": (
            "Technical screening only; PASS is not proof of authenticity. "
            "Review all flagged pages and compare cleaned images with the unchanged original."
        ),
    }
    write_json(job_dir / "result.json", response)
    status.update(status=overall_status, stage="DONE", progress=None)
    LOG.info("[%s] finished %s in %.1fs", job_id, overall_status, time.monotonic() - started,
             extra={"stage": "DONE", "job_status": overall_status,
                    "duration_s": response["processing_seconds"],
                    "source_pages": source_page_count, "prescriptions": len(results)})
    emit_metrics({
        "PrescriptionsCreated": len(results),
        "PrescriptionsReviewRequired": sum(
            r["quality_status"] != "PASS" or r["extraction_status"] != "EXTRACTED"
            for r in results),
        "PagesProcessed": source_page_count,
    })
    return response
