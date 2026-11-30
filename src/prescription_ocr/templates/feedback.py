"""Feedback loop: records approved by users in the application come back here.

For each approved record:
  1. Find what was originally sent (the extraction ledger).
  2. Compare field by field and classify every difference:
       mapping      - the template read the wrong place or missed a value/row
                      (empty -> value, value -> empty, or a dissimilar value)
       ocr          - right place, misread characters (similar text, e.g. "Sertra1ine")
       handwriting  - the reviewer resolved a "[handwritten: ...]" value
       other        - site, address or prescription date (not template labels)
  3. Apply the template lifecycle:
       template in its review window (new: 7 days or 20 feedbacks, whichever first)
                              -> the feedback is collected (approval or correction) and,
                                 once any collected feedback has corrections, the template
                                 is retrained at once from ALL feedback collected in the
                                 window; outputs stay flagged until the window ends
       active template with mapping differences
                              -> change requested: template suspect, a corrected version
                                 is learned (queued) and opens a new review window
  4. Keep each approved record as labelled data, one encrypted file per record in the
     feedback folder of the day it was received:
         feedback/<yyyy>/<MMM>/<dd>/<extraction id>-<id>.json.enc
     holding the prescription number, file name and extraction date, the OCR output that
     was sent, the user-approved output and the differences (see feedback_document()).
     A small index entry per feedback (no patient data) records the outcome and the file.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections import Counter
from datetime import timedelta
from difflib import SequenceMatcher
from typing import Any, Callable

from ..output_contract import ALLERGY_FIELDS, IN_FIELDS, NOT_FIELDS
from ..schemas import norm
from . import lifecycle as lc
from .engine import (TemplateEngine, mapping_signature, status_fields, template_pk, version_sk, window_item,
                     window_pk)
from .fingerprint import compact, is_personal, label_inventory, layout_hash, page_values
from .nova import NovaError
from .store import MONTHS, ConditionFailed, Put, Update

LOG = logging.getLogger(__name__)

PATIENT_TEMPLATE_FIELDS = {'patient_name': 'name', 'date_of_birth': 'date_of_birth',
                           'prisoner_number': 'prisoner_number'}
OTHER_SCALARS = ('site_name', 'address', 'prescription_date')
SECTIONS = {'in_possession': ('in_possession_medicines', IN_FIELDS, 'drug_name'),
            'not_in_possession': ('not_in_possession_medicines', NOT_FIELDS, 'drug_name'),
            'allergy': ('allergies', ALLERGY_FIELDS, 'allergy_or_sensitivity')}
_ID = re.compile(r'^[A-Za-z0-9._:\-]{1,128}$')
_HANDWRITTEN = re.compile(r'\[handwritten:[^\]]*\]', re.IGNORECASE)
MAX_REMAP_ATTEMPTS = 5


class FeedbackValidationError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__('; '.join(errors))
        self.errors = errors


class ExtractionNotFound(Exception):
    pass


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------
def _n(value: Any) -> str:
    return ' '.join(str(value if value is not None else '').split()).casefold()


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def _classify(sent: Any, approved: Any, ocr_similarity: float) -> tuple[str, str] | None:
    """(kind, category) for one field, or None when unchanged."""
    s, a = _n(sent), _n(approved)
    if s == a:
        return None
    if _HANDWRITTEN.search(str(sent or '')):
        return 'modified', 'handwriting'
    if not s:
        return 'added', 'mapping'
    if not a:
        return 'removed', 'mapping'
    return 'modified', ('ocr' if _ratio(s, a) >= ocr_similarity else 'mapping')


def _align(sent_rows: list[dict], approved_rows: list[dict], key: str) -> tuple[list, list, list]:
    """Pair rows by their key field (drug name / allergy); returns pairs, extra approved, extra sent."""
    pairs, used = [], set()
    for ai, arow in enumerate(approved_rows):
        best, best_score = None, 0.0
        for si, srow in enumerate(sent_rows):
            if si in used:
                continue
            score = _ratio(_n(srow.get(key)), _n(arow.get(key)))
            if score > best_score:
                best, best_score = si, score
        if best is not None and best_score >= .6:
            used.add(best)
            pairs.append((best, ai))
    paired_a = {ai for _, ai in pairs}
    extra_approved = [ai for ai in range(len(approved_rows)) if ai not in paired_a]
    # Unkeyed leftovers pair up in order (a row whose drug name was blank, say).
    extra_sent = [si for si in range(len(sent_rows)) if si not in used]
    while extra_approved and extra_sent:
        pairs.append((extra_sent.pop(0), extra_approved.pop(0)))
    return pairs, extra_approved, extra_sent


def diff_records(sent: dict, approved: dict, ocr_similarity: float = .8) -> list[dict]:
    """Differences between the record sent and the record the user approved.

    Only fields present in the approved record are compared, so the application may
    send back just the fields it shows to users.
    """
    diffs = []
    for name in list(PATIENT_TEMPLATE_FIELDS) + list(OTHER_SCALARS):
        if name not in approved:
            continue
        found = _classify(sent.get(name), approved.get(name), ocr_similarity)
        if found:
            kind, category = found
            if name in OTHER_SCALARS and category == 'mapping':
                category = 'other'
            diffs.append({'section': 'patient' if name in PATIENT_TEMPLATE_FIELDS else 'document', 'row': None,
                          'field': name, 'sent': sent.get(name), 'approved': approved.get(name),
                          'kind': kind, 'category': category})
    for section, (_kind, fields, key) in SECTIONS.items():
        if section not in approved or not isinstance(approved.get(section), list):
            continue
        sent_rows = [r for r in sent.get(section) or [] if isinstance(r, dict)]
        approved_rows = [r for r in approved[section] if isinstance(r, dict)]
        pairs, extra_approved, extra_sent = _align(sent_rows, approved_rows, key)
        for si, ai in pairs:
            for fld in fields:
                if fld not in approved_rows[ai]:
                    continue
                found = _classify(sent_rows[si].get(fld), approved_rows[ai].get(fld), ocr_similarity)
                if found:
                    diffs.append({'section': section, 'row': ai, 'field': fld, 'sent': sent_rows[si].get(fld),
                                  'approved': approved_rows[ai].get(fld), 'kind': found[0], 'category': found[1]})
        for ai in extra_approved:
            diffs.append({'section': section, 'row': ai, 'field': None, 'sent': None,
                          'approved': {f: approved_rows[ai].get(f) for f in fields if f in approved_rows[ai]},
                          'kind': 'row_added', 'category': 'mapping'})
        for si in extra_sent:
            diffs.append({'section': section, 'row': si, 'field': None,
                          'sent': {f: sent_rows[si].get(f) for f in fields}, 'approved': None,
                          'kind': 'row_removed', 'category': 'mapping'})
    return diffs


def correction_paths(diffs: list[dict]) -> list[str]:
    """Template fields the reviewer corrected ('patient|name', 'tables|<table>|<field>')."""
    paths = set()
    for d in diffs:
        if d['category'] != 'mapping' or not d.get('approved'):
            continue
        if d['section'] == 'patient':
            paths.add(f"patient|{PATIENT_TEMPLATE_FIELDS[d['field']]}")
        elif d['section'] in SECTIONS:
            kind = SECTIONS[d['section']][0]
            fields = [f for f, v in d['approved'].items() if v] if isinstance(d['approved'], dict) else [d['field']]
            paths.update(f'tables|{kind}|{f}' for f in fields)
    return sorted(paths)


def _path(text: str) -> tuple:
    return tuple(text.split('|'))


def _approved_values(approved: dict) -> set[str]:
    """Every value in an approved record, normalised: never taken as a label."""
    out: set[str] = set()
    for value in approved.values():
        rows = value if isinstance(value, list) else [value]
        for row in rows:
            for v in (row.values() if isinstance(row, dict) else [row]):
                if v and not isinstance(v, (dict, list)) and norm(str(v)):
                    out.add(norm(str(v)))
    return out


def outcome_of(diffs: list[dict]) -> str:
    categories = {d['category'] for d in diffs}
    if 'mapping' in categories:
        return 'approved_with_template_corrections'
    if categories:
        return 'approved_with_other_corrections'
    return 'approved_unchanged'


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def extraction_id_for(job_id: str, prescription_number: Any) -> str:
    return f'{job_id}-{int(prescription_number):03d}'


CONTRACT_KEYS = {'patient_name', 'prisoner_number', 'date_of_birth', 'prescription_location', 'in_possession',
                 'not_in_possession', 'allergy', 'flag_for_review', 'file_name', 'prescription_number'}
META_KEYS = ('feedback_id', 'approved_by', 'approved_at', 'comment', 'extraction_id')


def _is_record(value: Any) -> bool:
    return isinstance(value, dict) and bool(CONTRACT_KEYS & set(value))


def split_payload(payload: Any) -> list[dict]:
    """Turn a webhook body into one feedback item per approved prescription.

    Accepted bodies (the application sends back what SigCare delivered, as approved):
      * one prescription record (the prescription JSON), optionally with approved_by /
        approved_at / feedback_id / extraction_id beside its fields;
      * a job result: {"job_id": ..., "results": [{"prescription_number": .., "prescription": {..}}, ..]};
      * a list of either;
      * the explicit form {"feedback_id", "approved_record", ...} (still supported).
    """
    if isinstance(payload, list):
        return [item for part in payload for item in split_payload(part)]
    if not isinstance(payload, dict):
        return [payload]                                   # rejected by validate_feedback
    if 'approved_record' in payload:
        return [payload]
    if isinstance(payload.get('feedback'), list):
        return [item for part in payload['feedback'] for item in split_payload(part)]
    if isinstance(payload.get('results'), list):
        meta = {k: payload[k] for k in ('approved_by', 'approved_at', 'comment') if k in payload}
        items = []
        for result in payload['results']:
            if not isinstance(result, dict):
                items.append(result)
                continue
            record = result.get('prescription') if isinstance(result.get('prescription'), dict) else result
            item = {**meta, 'approved_record': record}
            for key in ('extraction_id', 'feedback_id', 'approved_by', 'approved_at'):
                if result.get(key):
                    item[key] = result[key]
            if 'extraction_id' not in item and payload.get('job_id') and result.get('prescription_number'):
                item['job_id'], item['prescription_number'] = payload['job_id'], result['prescription_number']
            items.append(item)
        return items
    if _is_record(payload):
        item = {k: payload[k] for k in META_KEYS if k in payload}
        item['approved_record'] = {k: v for k, v in payload.items() if k not in META_KEYS}
        return [item]
    return [payload]


def _derived_feedback_id(identity: str, record: dict) -> str:
    """Same approval sent twice -> same id (reported as duplicate); a later edit -> a new id."""
    canonical = json.dumps(record, sort_keys=True, ensure_ascii=False, default=str)
    return 'auto-' + hashlib.sha256(f'{identity}\n{canonical}'.encode()).hexdigest()[:32]


def validate_feedback(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise FeedbackValidationError(['feedback must be a JSON object (the approved prescription record)'])
    errors, out = [], {}
    record = payload.get('approved_record')
    if not isinstance(record, dict) or not record:
        errors.append('approved_record must be a non-empty object (the approved prescription JSON)')
        record = {}
    elif not _is_record(record):
        errors.append('approved_record does not look like a SigCare prescription record')
    else:
        # The delivered JSON gives values as {"value", "coordinates"}; compare plain values.
        from ..coordinates import strip_coordinates
        record = strip_coordinates(record)
        out['approved_record'] = record

    extraction_id = payload.get('extraction_id')
    location = payload.get('prescription_location') or record.get('prescription_location')
    if extraction_id:
        if not isinstance(extraction_id, str) or not _ID.match(extraction_id):
            errors.append('extraction_id is not valid')
        else:
            out['extraction_id'] = extraction_id
    else:
        job_id, number = payload.get('job_id'), payload.get('prescription_number')
        if isinstance(job_id, str) and _ID.match(job_id) and str(number).strip().isdigit():
            out['extraction_id'] = extraction_id_for(job_id, number)
        elif isinstance(location, str) and location.strip():
            out['prescription_location'] = location.strip()
        else:
            errors.append("give extraction_id, job_id and prescription_number, or the record's prescription_location")

    for name, default in (('feedback_id', None), ('approved_by', 'application')):
        if name not in payload:
            if default:
                out[name] = default
            continue
        value = payload.get(name)
        if not isinstance(value, str) or not _ID.match(value.strip()):
            errors.append(f'{name} must be 1-128 chars: letters, digits, . _ : -')
        else:
            out[name] = value.strip()

    approved_at = payload.get('approved_at')
    if approved_at in (None, ''):
        out['approved_at'] = lc.iso(lc.now_utc())
    else:
        try:
            dt = lc.parse_iso(str(approved_at))
            if (dt - lc.now_utc()).total_seconds() > 300:
                errors.append('approved_at is in the future')
            else:
                out['approved_at'] = lc.iso(dt)
        except ValueError as exc:
            errors.append(f'approved_at is not a valid ISO-8601 timestamp: {exc}')
    comment = payload.get('comment')
    if comment is not None:
        if not isinstance(comment, str) or len(comment) > 2000:
            errors.append('comment must be a string of at most 2000 characters')
        else:
            out['comment'] = comment
    if errors:
        raise FeedbackValidationError(errors)
    return out


# ---------------------------------------------------------------------------
# Dated feedback documents
# ---------------------------------------------------------------------------
FEEDBACK_SCHEMA = 'sigcare.feedback.v1'


def _month_name(month: int) -> str:
    """Month folder name in the S3 worker's style (SIGCARE_S3_MONTH_CASE: title | lower | upper)."""
    name = MONTHS[month - 1]
    case = os.getenv('SIGCARE_S3_MONTH_CASE', 'title').strip().lower()
    return name.upper() if case == 'upper' else name if case == 'lower' else name.title()


def feedback_day_folder(when_utc) -> str:
    """feedback/<yyyy>/<MMM>/<dd>/ for the day (SIGCARE_S3_TIMEZONE, default Europe/London)."""
    from zoneinfo import ZoneInfo
    local = when_utc.astimezone(ZoneInfo(os.getenv('SIGCARE_S3_TIMEZONE', 'Europe/London').strip() or 'Europe/London'))
    return f'feedback/{local.year:04d}/{_month_name(local.month)}/{local.day:02d}/'


def feedback_month_prefix(month: str) -> str:
    """feedback/<yyyy>/<MMM>/ for 'YYYY-MM'."""
    year, mon = month.split('-')
    return f'feedback/{int(year):04d}/{_month_name(int(mon))}/'


def feedback_date_prefix(day: str) -> str:
    """feedback/<yyyy>/<MMM>/<dd>/ for 'YYYY-MM-DD'."""
    year, mon, dd = day.split('-')
    return f'feedback/{int(year):04d}/{_month_name(int(mon))}/{int(dd):02d}/'


def _clean(value) -> str:
    return ' '.join(str(value if value is not None else '').split())


def record_identity(ledger: dict, approved: dict) -> dict:
    """Prescription number, file name and extraction date for one approved record.

    Taken from what SigCare sent (the ledger) and checked against the approved record:
    a record whose prescription_number or file_name disagrees with the prescription it
    was matched to is rejected, and all three must be known."""
    sent = ledger.get('output') or {}
    errors, out = [], {}
    for name in ('prescription_number', 'file_name'):
        sent_value, approved_value = _clean(sent.get(name)), _clean(approved.get(name))
        if sent_value and approved_value and sent_value.casefold() != approved_value.casefold():
            errors.append(f'{name} in the approved record ({approved_value!r}) does not match the '
                          f'prescription it was matched to ({sent_value!r})')
        value = sent_value or approved_value
        if not value:
            errors.append(f'{name} is missing for this prescription')
        out[name] = value
    out['extraction_date'] = ledger.get('extracted_at') or ''
    if not out['extraction_date']:
        errors.append('the date of extraction is not known for this prescription')
    if errors:
        raise FeedbackValidationError(errors)
    return out


def feedback_document(fb: dict, ledger: dict, identity: dict, diffs: list[dict], outcome: str,
                      effect: str, template: dict, status: str | None, source: str, received_at: str) -> dict:
    """The stored feedback file: identity, OCR output, user-approved output and differences."""
    sent = ledger.get('output') or {}
    return {
        'schema': FEEDBACK_SCHEMA,
        'feedback_id': fb['feedback_id'],
        'received_at': received_at,
        'approved_at': fb.get('approved_at'),
        'approved_by': fb.get('approved_by'),
        'source': source,
        'comment': fb.get('comment'),
        'extraction_id': fb['extraction_id'],
        'prescription_number': identity['prescription_number'],
        'file_name': identity['file_name'],
        'extraction_date': identity['extraction_date'],
        'prescription_location': ledger.get('prescription_location') or sent.get('prescription_location'),
        'original_pdf_location': sent.get('original_pdf_location'),
        'template': {'template_id': template.get('template_id'), 'template_version': template.get('version'),
                     'status_at_extraction': ledger.get('template_status_at_extraction'),
                     'status_at_feedback': status},
        'outcome': outcome,
        'effect': effect,
        'change_counts': {c: sum(d['category'] == c for d in diffs) for c in ('mapping', 'ocr', 'handwriting', 'other')},
        'ocr_output': sent,
        # What extraction read before learned rules changed it (only when they did).
        'ocr_output_raw': ledger.get('raw_output'),
        'approved_output': fb['approved_record'],
        'differences': diffs,
    }


def feedback_documents(store, prefix: str = 'feedback/') -> list[dict]:
    """Every stored feedback file under prefix, oldest first."""
    docs = []
    for name in store.list_documents(prefix):
        try:
            doc = store.get_document(name)
        except Exception:
            LOG.exception('Could not read feedback file %s', name)
            continue
        if doc:
            docs.append({**doc, '_document': name})
    return sorted(docs, key=lambda d: str(d.get('received_at', '')))


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------
class FeedbackService:
    def __init__(self, engine: TemplateEngine):
        self.engine = engine
        self.store = engine.store
        self.cfg = engine.cfg

    def get_feedback(self, feedback_id: str) -> dict | None:
        return self.store.get(f'FEEDBACK#{feedback_id}', 'FEEDBACK')

    @staticmethod
    def _duplicate(existing: dict) -> dict:
        return {'feedback_id': existing.get('feedback_id'), 'status': 'duplicate',
                'extraction_id': existing.get('extraction_id'),
                'prescription_number': existing.get('prescription_number'), 'file_name': existing.get('file_name'),
                'extraction_date': existing.get('extraction_date'), 'stored_as': existing.get('document'),
                'outcome': existing.get('outcome'), 'effect': existing.get('effect')}

    def submit(self, payload: Any, source: str = 'webhook') -> dict:
        """Store and apply one approved record. Raises FeedbackValidationError / ExtractionNotFound."""
        fb = validate_feedback(payload)
        if 'extraction_id' not in fb:
            location = fb.pop('prescription_location')
            extraction_id = self.engine.extraction_id_for_location(location)
            if not extraction_id:
                raise ExtractionNotFound(
                    'No record of a prescription at that prescription_location: unknown, older than the '
                    f'{self.cfg.ledger_ttl_days}-day retention, or extracted with the template repository off')
            fb['extraction_id'] = extraction_id
        fb.setdefault('feedback_id', _derived_feedback_id(fb['extraction_id'], fb['approved_record']))
        existing = self.get_feedback(fb['feedback_id'])
        if existing:
            return self._duplicate(existing)
        ledger = self.engine.get_extraction(fb['extraction_id'])
        if not ledger:
            raise ExtractionNotFound(
                f"No record of extraction {fb['extraction_id']}: unknown id, older than the "
                f"{self.cfg.ledger_ttl_days}-day retention, or extracted with the template repository off")

        identity = record_identity(ledger, fb['approved_record'])
        diffs = diff_records(ledger['output'], fb['approved_record'], self.cfg.ocr_similarity)
        template_change = any(d['category'] == 'mapping' for d in diffs)
        outcome = outcome_of(diffs)
        tid, ver = ledger.get('template_id'), ledger.get('template_version')
        received = lc.now_utc()
        document = (feedback_day_folder(received) + f"{fb['extraction_id']}-"
                    + hashlib.sha256(fb['feedback_id'].encode()).hexdigest()[:12] + '.json.enc')
        written_effect = None

        paths = correction_paths(diffs)
        window = None
        for _attempt in range(4):
            template = self.engine.get_template(tid, int(ver)) if tid else None
            status = template.get('status') if template else None
            latest = self.engine.latest_version(tid) if tid else None
            window = self.engine.ensure_window(latest)
            # Collected while the template is still in review (its latest version provisional).
            in_window = bool(latest) and latest.get('status') == lc.PROVISIONAL and \
                lc.window_open(window, lc.now_utc(), self.cfg)
            effect, new_status = lc.decide_effect(status, template_change, in_window)
            when = lc.iso(lc.now_utc())
            change_counts = {c: sum(d['category'] == c for d in diffs) for c in ('mapping', 'ocr', 'handwriting', 'other')}
            if effect != written_effect:
                # The full record (patient data) goes in the dated feedback file, written first.
                self.store.put_document(document, feedback_document(
                    fb, ledger, identity, diffs, outcome, effect, template or {}, status, source, lc.iso(received)))
                written_effect = effect
            # The index entry holds no patient data: outcome and where the file is.
            item = {
                'pk': f"FEEDBACK#{fb['feedback_id']}", 'sk': 'FEEDBACK',
                'gsi1pk': f'FEEDBACK#{when[:7]}', 'gsi1sk': f"{when}#{fb['feedback_id']}",
                **{k: v for k, v in fb.items() if k not in ('approved_record', 'comment')},
                'source': source, 'received_at': lc.iso(received),
                **identity,
                'template_id': tid, 'template_version': ver, 'template_status_at_feedback': status,
                'outcome': outcome, 'effect': effect, 'change_counts': change_counts,
                'document': document,
            }
            ops: list = [Put(item, if_absent=True)]
            if effect in (lc.EFFECT_COUNTED, lc.EFFECT_COLLECTED):
                corrected = effect == lc.EFFECT_COLLECTED
                item['review_window'] = int(window['window_no'])
                ops.append(Update(template_pk(tid), version_sk(ver), expect={'status': status},
                                  add={'change_requests' if corrected else 'reviewed_docs': 1},
                                  set={'last_reviewed_at': when}))
                # Every feedback in the window retrains the template from all the window's feedback,
                # once any of it has corrections (approvals vote for the labels they confirm).
                retrain = corrected or int(window.get('corrections') or 0) > 0
                ops.append(Update(window_pk(tid), 'WINDOW', expect={'state': 'open', 'window_no': window['window_no']},
                                  add={'feedback': 1, 'corrections' if corrected else 'approvals': 1,
                                       **({'retrain_requested': 1} if retrain else {})},
                                  append={'members': {'feedback_id': fb['feedback_id'], 'received_at': lc.iso(received),
                                                      'version': int(ver), 'corrected': paths if corrected else []}},
                                  set={'last_feedback_at': when,
                                       **({'gsi1pk': 'RETRAIN#PENDING', 'gsi1sk': when} if retrain else {})}))
            elif effect == lc.EFFECT_REMAP:
                ops.append(Update(template_pk(tid), version_sk(ver), expect={'status': status},
                                  add={'change_requests': 1},
                                  set={**status_fields(new_status, tid, ver, when),
                                       'status_reason': f"corrections in feedback {fb['feedback_id']}"}))
                ops.append(Put({'pk': f"REMAP#{fb['feedback_id']}", 'sk': 'QUEUE', 'gsi1pk': 'REMAP#PENDING',
                                'gsi1sk': when, 'feedback_id': fb['feedback_id'], 'template_id': tid,
                                'template_version': ver, 'extraction_id': fb['extraction_id'],
                                'prescription_location': ledger.get('prescription_location'),
                                'queued_at': when, 'attempts': 0}, if_absent=True))
            try:
                self.store.transact(ops)
            except ConditionFailed as exc:
                if exc.index == 0:     # sent twice at once: the other request stored it
                    return self._duplicate(self.get_feedback(fb['feedback_id']) or {})
                continue          # template status changed meanwhile: re-read and retry
            break
        else:
            self.store.delete_document(document)
            raise RuntimeError('template kept changing while applying feedback; please retry')

        template_status = new_status or status
        promoted_by = None
        review = None
        if effect in (lc.EFFECT_COUNTED, lc.EFFECT_COLLECTED):
            window = self.engine.window(tid) or {}
            latest = self.engine.latest_version(tid) or {}
            promoted_by = self.engine.try_promote(tid, int(latest.get('version') or ver))
            if promoted_by and int(latest.get('version') or 0) == int(ver):
                template_status = lc.ACTIVE
            review = self.window_summary(self.engine.window(tid) or window, promoted_by)
        if effect in (lc.EFFECT_REMAP, lc.EFFECT_COLLECTED):
            self.engine.invalidate()
        LOG.info('Feedback %s for %s: %s, %s', fb['feedback_id'], fb['extraction_id'], outcome, effect)
        return {'feedback_id': fb['feedback_id'], 'status': 'accepted', 'extraction_id': fb['extraction_id'],
                **identity, 'stored_as': document,
                'outcome': outcome, 'effect': effect, 'template_id': tid, 'template_version': ver,
                'template_status': template_status, 'change_counts': item['change_counts'],
                **({'review_window': review} if review else {}),
                **({'promoted_by': promoted_by} if promoted_by else {})}

    def window_summary(self, window: dict, promoted_by: str | None = None) -> dict:
        """Where a template's review window stands (counts only)."""
        closes = lc.parse_iso(window['started_at']) + timedelta(days=self.cfg.review_window_days)
        return {'state': window.get('state'), 'feedback': int(window.get('feedback') or 0),
                'feedback_limit': self.cfg.fast_track_reviews, 'approvals': int(window.get('approvals') or 0),
                'corrections': int(window.get('corrections') or 0), 'ends_by': lc.iso(closes),
                'retraining': ('queued' if lc.retrain_pending(window) else
                               'done' if int(window.get('retrains') or 0) else 'not_needed'),
                'current_version': window.get('current_version'),
                **({'closed_by': window.get('closed_by') or promoted_by} if window.get('state') == 'closed' else {})}

    def export(self, month: str | None = None, day: str | None = None) -> list[dict]:
        """Stored feedback files for one month (YYYY-MM) or one day (YYYY-MM-DD), oldest first."""
        prefix = feedback_date_prefix(day) if day else feedback_month_prefix(month) if month else 'feedback/'
        return [{k: v for k, v in doc.items() if k != '_document'} for doc in feedback_documents(self.store, prefix)]


# ---------------------------------------------------------------------------
# Relearning a template from approved values
# ---------------------------------------------------------------------------
def _words(doc):
    return [b for b in doc.blocks if b.get('BlockType') == 'WORD']


def locate_value(doc, value: str, page: int | None = None):
    """Words on the page that best match an approved value; (words, score)."""
    target = norm(value)
    if not target:
        return [], 0.0
    size = len(target.split())
    best, best_score = [], 0.0
    for line in doc.lines(page) if page else doc.lines():
        words = doc.child_words(line)
        for start in range(len(words)):
            for length in range(max(1, size - 1), size + 2):
                chunk = words[start:start + length]
                if not chunk:
                    continue
                score = _ratio(norm(' '.join(w.get('Text', '') for w in chunk)), target)
                if score > best_score:
                    best, best_score = chunk, score
    return best, best_score


def label_for_value(doc, inventory: list[dict], words: list[dict],
                    values: set[str] | None = None) -> tuple[dict, str] | None:
    """The printed label left of, or above, a located value, and where the value sits.

    values: normalised personal values (the page's values and the approved values);
    a text matching one of them is never taken as a label."""
    if not words:
        return None
    boxes = [doc.reading_box(w) for w in words]
    left = min(b.get('Left', 0) for b in boxes)
    top = min(b.get('Top', 0) for b in boxes)
    bottom = max(b.get('Top', 0) + b.get('Height', 0) for b in boxes)
    right = max(b.get('Left', 0) + b.get('Width', 0) for b in boxes)
    page = words[0].get('Page', 1)
    # Same printed line as "Label: value": that label, whatever its wording.
    word_ids = {w['Id'] for w in words}
    for item in inventory:
        if item.get('line_id') and item['page'] == page:
            line = doc.index.get(item['line_id'])
            if line and word_ids & {w['Id'] for w in doc.child_words(line)}:
                return item, 'right'
    beside, above = [], []
    for item in inventory:
        if item['page'] != page or item['kind'] == 'column_header':
            continue
        lx, ly, lw, lh = item['box']
        if ly < bottom and ly + lh > top and lx + lw <= left + .02 and left - (lx + lw) < .35:
            beside.append((left - (lx + lw), item))
        elif (not item.get('has_value') and ly + lh <= top + .005 and top - (ly + lh) < .06
              and lx < right and lx + lw > left - .05):
            # A "Label: value" line above already has its own value; it is not this one's label.
            above.append((top - (ly + lh), item))
    if beside:
        return min(beside, key=lambda x: x[0])[1], 'right'
    if above:
        return min(above, key=lambda x: x[0])[1], 'below'
    # No known label: the approved value shows where to look, so the printed text
    # directly left of or above it is taken as the form's label ("Prison Ref").
    own = {w['Id'] for w in words}
    for line in doc.lines(page):
        if own & {w['Id'] for w in doc.child_words(line)}:
            continue
        text = ' '.join(line.get('Text', '').split()).strip(' :')
        if not text or len(text.split()) > 6 or is_personal(text, values):
            continue
        if ':' in line.get('Text', '') and line['Text'].split(':', 1)[1].strip():
            continue                     # a "Label: value" line belongs to its own value
        b = doc.reading_box(line)
        lx, ly, lw, lh = b.get('Left', 0), b.get('Top', 0), b.get('Width', 0), b.get('Height', 0)
        if ly < bottom and ly + lh > top and lx + lw <= left + .02 and left - (lx + lw) < .35:
            beside.append((left - (lx + lw), line, text))
        elif ly + lh <= top + .005 and top - (ly + lh) < .06 and lx < right and lx + lw > left - .05:
            above.append((top - (ly + lh), line, text))
    for group, position in ((beside, 'right'), (above, 'below')):
        if group:
            _, line, text = min(group, key=lambda x: x[0])
            label = {'id': f'L{len(inventory) + 1}', 'text': text, 'norm': norm(text), 'kind': 'learned_label',
                     'page': page, 'box': [round(v, 4) for v in (lambda b: (b.get('Left', 0), b.get('Top', 0),
                                                                            b.get('Width', 0), b.get('Height', 0)))(
                                                                                doc.reading_box(line))]}
            inventory.append(label)
            return label, position
    return None


def column_for_value(doc, inventory: list[dict], value: str, kind: str):
    """The column header label above table cells that hold an approved value."""
    target = norm(value)
    best, best_score = None, 0.0
    for t_index, table in enumerate(doc.tables):
        for (r, c), cell in doc.table_grid(table).items():
            score = _ratio(norm(cell.text), target)
            if score > best_score:
                best, best_score = (t_index, c), score
    if not best or best_score < .85:
        return None
    t_index, col = best
    return next((i for i in inventory if i['kind'] == 'column_header' and i.get('table') == t_index
                 and i.get('col') == col), None)


class Relearner:
    """Learns corrected template versions from approved values.

    Review window (new templates, and corrected versions of active templates): every
    feedback triggers retrain_window(), which re-reads every document collected in the
    window so far (each Textract read is done once and its labels cached), points at the
    label beside each approved value, and lets the documents vote on the label of every
    field any reviewer corrected - approvals vote too. Run straight after feedback arrives
    (the worker checks every poll) and at hourly housekeeping.

    Active templates: corrections are queued and grouped by template (run_pending): up to
    max_docs corrected documents vote the same way. Run by the month-end learning run, or
    hourly when SIGCARE_TEMPLATE_RELEARN=immediate.
    """

    def __init__(self, engine: TemplateEngine, ocr: Callable[[str], dict], max_docs: int | None = None):
        self.engine = engine
        self.store = engine.store
        self.ocr = ocr                  # prescription_location -> Textract response
        self.max_docs = max_docs or engine.cfg.learning_max_docs_per_template

    # ------------------------------------------------------------------ review window
    def retrain_windows(self, limit: int | None = None) -> list[dict]:
        """Retrain every template with feedback in its review window that is not learned yet."""
        results = []
        for window in self.store.query_gsi1('RETRAIN#PENDING')[:limit or None]:
            results.append(self.retrain_window(window['template_id']))
        return results

    def retrain_window(self, template_id: str) -> dict:
        engine = self.engine
        window = engine.window(template_id)
        if not window or window.get('state') != 'open' or not lc.retrain_pending(window):
            return {'template_id': template_id, 'status': 'skipped', 'reason': 'nothing new to learn'}
        requested = int(window.get('retrain_requested') or 0)
        try:
            outcome = self._retrain(window)
        except Exception as exc:
            LOG.exception('Retraining template %s from its review window failed', template_id)
            attempts = int(window.get('retrain_attempts') or 0) + 1
            give_up = attempts >= MAX_REMAP_ATTEMPTS
            # After repeated failures the template stays flagged (and is alerted on) until new feedback.
            self.store.update(Update(window_pk(template_id), 'WINDOW', add={'retrain_attempts': 1},
                                     set={'last_retrain_error': f'{type(exc).__name__}: {exc}'[:500],
                                          **({'retrain_failed': True} if give_up else {})},
                                     remove=('gsi1pk', 'gsi1sk') if give_up else ()))
            return {'template_id': template_id, 'status': 'failed' if give_up else 'retry',
                    'error': f'{type(exc).__name__}: {exc}'[:200]}
        done = {'retrain_done': requested, 'retrain_attempts': 0, 'retrain_failed': False,
                'last_retrain': {k: v for k, v in outcome.items() if k != 'template_id'},
                'last_retrain_at': lc.iso(lc.now_utc())}
        new = outcome.pop('_new', None)
        ops: list = []
        if new:
            done['current_version'] = new['version']
            ops = [Put(new, if_absent=True),
                   Update(template_pk(template_id), version_sk(outcome['previous_version']),
                          expect={'status': lc.PROVISIONAL},
                          set=status_fields(lc.SUPERSEDED, template_id, outcome['previous_version'], new['identified_at']))]
        window_ops = [Update(window_pk(template_id), 'WINDOW',
                             expect={'state': 'open', 'window_no': window['window_no'], 'retrain_requested': requested},
                             set=done, add={'retrains': 1 if new else 0}, remove=('gsi1pk', 'gsi1sk')),
                      # More feedback arrived while retraining: keep it queued for another run.
                      Update(window_pk(template_id), 'WINDOW', expect={'state': 'open', 'window_no': window['window_no']},
                             set=done, add={'retrains': 1 if new else 0})]
        for window_op in window_ops:
            try:
                self.store.transact(ops + [window_op])
                break
            except ConditionFailed as exc:
                if exc.index is not None and exc.index < len(ops):
                    return {'template_id': template_id, 'status': 'skipped',
                            'reason': 'the template changed while retraining; retried on the next run'}
        else:
            return {'template_id': template_id, 'status': 'skipped', 'reason': 'the review window ended meanwhile'}
        if new:
            self._lock_layout(template_id, new)
            engine.invalidate()
            LOG.info('Template %s retrained as v%s from %d feedback(s) in its review window (%d learned, %d unresolved)',
                     template_id, new['version'], outcome['documents'], len(outcome['learned']),
                     len(outcome['unresolved']))
        # The window may have ended with this feedback: promote now that its feedback is learned.
        latest = engine.latest_version(template_id)
        promoted = engine.try_promote(template_id, int(latest['version'])) if latest else None
        return {**outcome, **({'promoted_by': promoted} if promoted else {})}

    def _retrain(self, window: dict) -> dict:
        engine, cfg = self.engine, self.engine.cfg
        tid = window['template_id']
        latest = engine.latest_version(tid)
        if not latest:
            raise ValueError('template no longer exists')
        members = sorted(window.get('members') or [], key=lambda m: str(m.get('received_at', '')), reverse=True)
        members = members[:cfg.window_max_docs]
        paths = sorted({p for m in members for p in m.get('corrected') or []})
        base = {'template_id': tid, 'previous_version': int(latest['version']), 'documents': 0, 'skipped': [],
                'learned': [], 'unresolved': []}
        if not paths:
            return {**base, 'status': 'unchanged', 'reason': 'no corrections in the review window'}
        evidence, skipped = [], []
        for member in members:
            try:
                evidence.append(self._window_evidence(member, tid))
            except Exception as exc:          # one unreadable document does not stop the others
                LOG.warning('Feedback %s left out of retraining %s: %s', member['feedback_id'], tid, exc)
                skipped.append({'feedback_id': member['feedback_id'], 'reason': f'{type(exc).__name__}: {exc}'[:200]})
        if not evidence:
            raise ValueError('no document in the review window could be re-read: '
                             + '; '.join(s['reason'] for s in skipped)[:300])
        inventory, mapping, learned, unresolved, source = self._learn_mapping(
            latest, evidence, [_path(p) for p in paths])
        base.update(documents=len(evidence), skipped=skipped, learned=learned, unresolved=unresolved,
                    corrected_fields=paths)
        if mapping_signature(inventory, mapping) == mapping_signature(latest.get('inventory') or [],
                                                                      latest.get('mapping') or {}):
            return {**base, 'status': 'unchanged', 'reason': 'the collected feedback confirms the current version'}
        new_ver = int(latest['version']) + 1
        when = lc.iso(lc.now_utc())
        new = {
            'pk': template_pk(tid), 'sk': version_sk(new_ver),
            **status_fields(lc.PROVISIONAL, tid, new_ver, when),
            'template_id': tid, 'version': new_ver, 'identified_at': when,
            'window_started_at': window['started_at'], 'review_window': window['window_no'],
            'reviewed_docs': 0, 'change_requests': 0,
            'site': latest.get('site'), 'site_key': latest.get('site_key') or '',
            'layout_hash': layout_hash(inventory, latest.get('site_key') or ''), 'inventory': compact(inventory),
            **engine.build_template_body(inventory, mapping),
            'mapping_source': source.replace('feedback', 'review_window'), 'created_from': evidence[0]['feedback_id'],
            'learned_from_feedback': [ev['feedback_id'] for ev in evidence],
            'evidence_documents': len(evidence), 'previous_version': int(latest['version']),
            'learned': learned, 'unresolved': unresolved,
        }
        return {**base, 'status': 'retrained', 'new_version': new_ver, '_new': new}

    def _window_evidence(self, member: dict, template_id: str) -> dict:
        """Labels beside every approved value on one collected document (Textract read once, cached).

        Only label texts and positions are cached - never the approved values."""
        fid = member['feedback_id']
        cached = self.store.get(f'EVIDENCE#{fid}', 'EVIDENCE')
        if not cached:
            feedback = self.store.get(f'FEEDBACK#{fid}', 'FEEDBACK')
            document = self.store.get_document(feedback['document']) if feedback and feedback.get('document') else None
            if not document:
                raise ValueError('feedback record no longer exists (retention period passed)')
            location = document.get('prescription_location') or ''
            if not location.startswith('s3://'):
                raise ValueError(f'split prescription is not in S3 ({location!r}); cannot re-read it')
            from ..document_parser import Document
            doc = Document(self.ocr(location))
            inventory = label_inventory(doc)
            approved = document.get('approved_output') or {}
            personal = page_values(doc) | _approved_values(approved)
            found: dict[str, dict] = {}
            for name, fld in PATIENT_TEMPLATE_FIELDS.items():
                value = approved.get(name)
                if not value or isinstance(value, (dict, list)):
                    continue
                words, score = locate_value(doc, str(value))
                hit = label_for_value(doc, inventory, words, personal) if score >= .85 else None
                if hit:
                    found[f'patient|{fld}'] = {'label': hit[0], 'position': hit[1]}
            for section, (kind, fields, _key) in SECTIONS.items():
                rows = [r for r in approved.get(section) or [] if isinstance(r, dict)]
                for fld in fields:
                    for row in rows[:3]:
                        value = row.get(fld)
                        if not value or len(norm(str(value))) < 2:
                            continue
                        header = column_for_value(doc, inventory, str(value), kind)
                        if header:
                            found[f'tables|{kind}|{fld}'] = {'label': header, 'position': 'column'}
                            break
            cached = {'pk': f'EVIDENCE#{fid}', 'sk': 'EVIDENCE', 'feedback_id': fid, 'template_id': template_id,
                      'received_at': member.get('received_at') or feedback.get('received_at'),
                      'inventory': inventory, 'found': found}
            self.store.put(cached)
        return {'feedback_id': fid, 'inventory': cached['inventory'],
                'found': {_path(p): (f['label'], f['position']) for p, f in cached['found'].items()},
                'unresolved': set()}

    # ------------------------------------------------------------------ active templates (queued)
    def run_pending(self, limit: int = 10) -> list[dict]:
        """Relearn up to `limit` templates that have queued corrections."""
        pending = self.store.query_gsi1('REMAP#PENDING')
        groups: dict[tuple, list[dict]] = {}
        for item in sorted(pending, key=lambda i: str(i.get('queued_at', '')), reverse=True):
            groups.setdefault((item['template_id'], int(item['template_version'])), []).append(item)
        results = []
        for items in list(groups.values())[:limit]:
            try:
                outcome = self.relearn_group(items)
                for item in items:
                    self.store.update(Update(item['pk'], item['sk'],
                                             set={'state': 'done', 'result': outcome, 'done_at': lc.iso(lc.now_utc())},
                                             remove=('gsi1pk', 'gsi1sk')))
                results.append({'feedback_ids': [i['feedback_id'] for i in items],
                                'feedback_id': items[0]['feedback_id'], **outcome})
            except Exception as exc:
                LOG.exception('Relearning template %s failed', items[0]['template_id'])
                for item in items:
                    attempts = int(item.get('attempts') or 0) + 1
                    give_up = attempts >= MAX_REMAP_ATTEMPTS
                    self.store.update(Update(item['pk'], item['sk'], add={'attempts': 1},
                                             set={'last_error': f'{type(exc).__name__}: {exc}'[:500],
                                                  **({'gsi1pk': 'REMAP#FAILED', 'state': 'failed'} if give_up else {})}))
                results.append({'feedback_ids': [i['feedback_id'] for i in items],
                                'feedback_id': items[0]['feedback_id'],
                                'status': 'failed' if int(items[0].get('attempts') or 0) + 1 >= MAX_REMAP_ATTEMPTS
                                else 'retry', 'error': f'{type(exc).__name__}: {exc}'[:200]})
        return results

    def relearn(self, queued: dict) -> dict:
        return self.relearn_group([queued])

    def _evidence(self, queued: dict, old: dict) -> dict:
        """Re-read one approved document and find the label beside each corrected value."""
        feedback = self.store.get(f"FEEDBACK#{queued['feedback_id']}", 'FEEDBACK')
        document = self.store.get_document(feedback['document']) if feedback and feedback.get('document') else None
        if not document:
            raise ValueError('feedback record no longer exists (retention period passed)')
        diffs = document['differences']
        location = queued.get('prescription_location') or ''
        if not location.startswith('s3://'):
            raise ValueError(f'split prescription is not in S3 ({location!r}); cannot re-read it')
        from ..document_parser import Document
        doc = Document(self.ocr(location))
        inventory = label_inventory(doc)
        # Personal values on this page and in the approved record: never taken as labels.
        personal = page_values(doc) | {norm(str(d['approved'])) for d in diffs
                                       if d.get('approved') and not isinstance(d['approved'], dict)} | {
            norm(str(v)) for d in diffs if isinstance(d.get('approved'), dict) for v in d['approved'].values() if v}
        found, unresolved = {}, set()
        for d in diffs:
            if d['category'] != 'mapping' or not d.get('approved') or d['kind'] == 'row_removed':
                continue
            if d['section'] == 'patient':
                fld = PATIENT_TEMPLATE_FIELDS[d['field']]
                words, score = locate_value(doc, str(d['approved']))
                hit = label_for_value(doc, inventory, words, personal) if score >= .85 else None
                if hit:
                    found[('patient', fld)] = hit
                else:
                    unresolved.add(('patient', fld))
            elif d['section'] in SECTIONS:
                kind = SECTIONS[d['section']][0]
                values = d['approved'] if isinstance(d['approved'], dict) else {d['field']: d['approved']}
                for fld, value in values.items():
                    if not value:
                        continue
                    header = column_for_value(doc, inventory, str(value), kind)
                    if header:
                        found[('tables', kind, fld)] = (header, 'column')
                    else:
                        unresolved.add(('tables', kind, fld))
        return {'queued': queued, 'feedback_id': queued['feedback_id'], 'doc': doc, 'inventory': inventory,
                'found': found, 'unresolved': unresolved}

    def relearn_group(self, items: list[dict]) -> dict:
        engine = self.engine
        items = sorted(items, key=lambda i: str(i.get('queued_at', '')), reverse=True)[:self.max_docs]
        tid, old_ver = items[0]['template_id'], int(items[0]['template_version'])
        latest = engine.latest_version(tid)
        if latest and int(latest['version']) > old_ver:
            return {'status': 'skipped', 'reason': f"already relearned as v{latest['version']}"}
        old = engine.get_template(tid, old_ver)
        evidence = [self._evidence(item, old) for item in items]
        inventory, mapping, learned, unresolved, source = self._learn_mapping(old, evidence)

        new_ver = int(latest['version'] if latest else old_ver) + 1
        when = lc.iso(lc.now_utc())
        new = {
            'pk': template_pk(tid), 'sk': version_sk(new_ver),
            **status_fields(lc.PROVISIONAL, tid, new_ver, when),
            'template_id': tid, 'version': new_ver, 'identified_at': when,
            'reviewed_docs': 0, 'change_requests': 0,
            'site': (old or latest or {}).get('site'), 'site_key': (old or latest or {}).get('site_key') or '',
            'layout_hash': layout_hash(inventory, (old or latest or {}).get('site_key') or ''),
            'inventory': compact(inventory),
            **engine.build_template_body(inventory, mapping),
            'mapping_source': source, 'created_from': evidence[0]['queued']['extraction_id'],
            'learned_from_feedback': [ev['queued']['feedback_id'] for ev in evidence],
            'evidence_documents': len(evidence), 'previous_version': old_ver,
            'learned': learned, 'unresolved': unresolved,
        }
        # The corrected version opens a new review window (7 days or 20 feedbacks).
        current = engine.window(tid) or {}
        ops: list = [Put(new, if_absent=True),
                     Put(window_item(tid, new_ver, when, int(current.get('window_no') or 0) + 1))]
        if old and old.get('status') == lc.SUSPECT:
            ops.append(Update(template_pk(tid), version_sk(old_ver), expect={'status': lc.SUSPECT},
                              set=status_fields(lc.SUPERSEDED, tid, old_ver, when)))
        self.store.transact(ops)
        self._lock_layout(tid, new)
        engine.invalidate()
        LOG.info('Template %s relearned as v%s from %d document(s) (%d learned, %d unresolved)',
                 tid, new_ver, len(evidence), len(learned), len(unresolved))
        return {'status': 'relearned', 'template_id': tid, 'new_version': new_ver, 'documents': len(evidence),
                'learned': learned, 'unresolved': unresolved}

    # ------------------------------------------------------------------ shared
    def _lock_layout(self, tid: str, new: dict) -> None:
        lock_key = f"LAYOUT#{new['layout_hash']}"
        if not self.store.get(lock_key, 'LOCK'):
            try:
                self.store.put({'pk': lock_key, 'sk': 'LOCK', 'template_id': tid, 'created_at': new['identified_at']},
                               if_absent=True)
            except ConditionFailed:
                pass

    def _learn_mapping(self, old: dict | None, evidence: list[dict], paths: list[tuple] | None = None):
        """Vote the label of each corrected field across documents; start from what the rules and
        the old template knew; ask Nova (field names only) for fields no document resolved.

        paths: the fields to vote on (review window: every field any reviewer corrected);
        None votes every field found (queued corrections only look at corrected fields)."""
        engine = self.engine
        old = old or {}
        inventory = [dict(i) for i in evidence[0]['inventory']]      # the most recent document's layout
        tid = old.get('template_id')

        # Start from what the rules and the old template already knew, on this page's labels.
        mapping = engine.rule_mapping(inventory)
        by_norm = {}
        for item in inventory:
            by_norm.setdefault(item['norm'], item)
        for fld, anchor in (old.get('anchors') or {}).items():
            label = by_norm.get(anchor['norm'])
            if label and fld not in mapping['patient']:
                mapping['patient'][fld] = {'label': label['id'], 'position': anchor.get('position', 'right')}
        for kind, cols in (old.get('table_aliases') or {}).items():
            for fld, texts in cols.items():
                label = next((by_norm.get(norm(t)) for t in texts if by_norm.get(norm(t))), None)
                if label:
                    mapping['tables'].setdefault(kind, {})[fld] = label['id']

        # Corrections win, by vote across documents (most recent first breaks ties).
        wanted = set(paths) if paths is not None else None
        votes: dict[tuple, Counter] = {}
        samples: dict[tuple, dict] = {}
        for ev in evidence:
            for path, (label, position) in ev['found'].items():
                if wanted is not None and path not in wanted:
                    continue
                key = (label['norm'], position)
                votes.setdefault(path, Counter())[key] += 1
                samples.setdefault((path, key), label)
        learned = []
        for path, counter in sorted(votes.items()):
            (label_norm, position), count = counter.most_common(1)[0]
            label = by_norm.get(label_norm)
            if label is None:                           # seen on another document of this form only
                sample = samples[(path, (label_norm, position))]
                label = {**{k: sample[k] for k in ('text', 'norm', 'kind', 'page', 'box') if k in sample},
                         'id': f'L{len(inventory) + 1}'}
                inventory.append(label)
                by_norm[label_norm] = label
            voters = sum(1 for ev in evidence if path in ev['found'])
            if path[0] == 'patient':
                self._assign(mapping, path, label['id'], position)
                learned.append({'field': path[1], 'label': label['text'], 'position': position,
                                'agreement': f'{count}/{voters}'})
            else:
                self._assign(mapping, path, label['id'])
                learned.append({'table': path[1], 'field': path[2], 'label': label['text'],
                                'agreement': f'{count}/{voters}'})
        if wanted is not None:
            missing = {p for p in wanted if p not in votes}
        else:
            missing = {p for ev in evidence for p in ev['unresolved'] if p not in votes}
        unresolved = sorted('.'.join(p[1:]) if p[0] == 'tables' else p[1] for p in missing)

        source = 'feedback'
        if unresolved and engine.nova:
            try:
                # Field names only: the approved values are personal data and are not sent to Nova.
                nova_map = engine.nova.map_fields(compact(inventory), known=mapping, corrected_fields=unresolved)
                mapping = engine.merge_mapping(mapping, nova_map)
                source = 'feedback+nova'
            except NovaError as exc:
                LOG.warning('Nova could not help relearn %s: %s', tid, exc)
        return inventory, mapping, learned, unresolved, source

    @staticmethod
    def _assign(mapping: dict, path: tuple, label_id: str, position: str = 'right') -> None:
        # A label belongs to one field: drop it from wherever else it was mapped.
        for fld in list(mapping['patient']):
            if mapping['patient'][fld]['label'] == label_id:
                del mapping['patient'][fld]
        for kind in mapping['tables']:
            for fld in list(mapping['tables'][kind]):
                if mapping['tables'][kind][fld] == label_id:
                    del mapping['tables'][kind][fld]
        if path[0] == 'patient':
            mapping['patient'][path[1]] = {'label': label_id, 'position': position}
        else:
            mapping['tables'].setdefault(path[1], {})[path[2]] = label_id


def textract_reader(region: str | None = None) -> Callable[[str], dict]:
    """Default OCR for relearning: Textract on the split prescription already in S3."""
    from ..config import Config
    from ..textract_ocr import TextractOCR
    cfg = Config()
    ocr = TextractOCR(region or cfg.region)

    def read(location: str) -> dict:
        bucket, _, key = location[len('s3://'):].partition('/')
        return ocr.analyze_s3(bucket, key, poll_seconds=cfg.poll_seconds, timeout_seconds=cfg.timeout_seconds)
    return read
