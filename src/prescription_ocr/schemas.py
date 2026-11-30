import re
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import SequenceMatcher

BASE_PATIENT = {
    'name': ['patient name', 'name of patient', 'patient'],
    'date_of_birth': ['date of birth', 'dob', 'birth date'],
    'age': ['patient age', 'age'],
    'prisoner_number': ['prisoner number', 'prison number', 'prisoner no', 'prison no'],
    'wing': ['wing'],
    'landing_cell': ['landing cell', 'landing / cell', 'landing/cell', 'landing', 'cell', 'landing location']
}
BASE_TABLES = {
    'in_possession_medicines': {
        'drug_name': ['drug name', 'medicine name', 'medication name', 'drug'],
        'dose': ['dose', 'dosage'],
        'script_notes': ['script notes', 'script note'],
        'start_date': ['start date', 'commencement date'],
        'days_duration': ['days duration', 'duration days', 'duration'],
        'quantity': ['quantity', 'qty'],
        'medication_type': ['medication type', 'medicine type'],
        'possession_quantity': ['possession quantity', 'in possession quantity', 'ip quantity'],
        'possession_interval': ['possession interval', 'in possession interval', 'ip interval'],
        'medication_notes': ['medication notes', 'medicine notes', 'notes'],
        'prescriber_name': ['prescriber name'],
        'prescriber': ['prescriber']
    },
    'not_in_possession_medicines': {
        'drug_name': ['drug name', 'medicine name', 'medication name', 'drug'],
        # Most layouts have "Administration dose / time description"; some have "Dose" instead.
        'dose': ['dose', 'dosage'],
        'administration_dose_time_description': ['administration dose time description', 'administration dose / time description', 'administration dose', 'administration time description', 'dose time description'],
        'start_date': ['start date'],
        'end_date': ['end date', 'stop date'],
        'days_duration': ['days duration', 'duration days', 'duration'],
        'quantity': ['quantity', 'qty'],
        'medication_notes': ['medication notes', 'medicine notes', 'notes'],
        'prescriber_name': ['prescriber name'],
        'prescriber': ['prescriber'],
        'issuer': ['issuer', 'issued by', 'issuing clinician']
    },
    'allergies': {
        'start_date': ['start date', 'date'],
        'allergy_or_sensitivity': ['allergy or sensitivity', 'allergy sensitivity', 'allergy', 'sensitivity'],
        'end_date': ['end date', 'stop date', 'date ended']
    }
}
# ---------------------------------------------------------------------------
# Per-template label overlay
# ---------------------------------------------------------------------------
# A template can add the exact label wording a form uses ("Inmate No." for
# prisoner_number, "Medicine" for drug_name). label_overlay() applies those extra
# aliases to PATIENT and TABLES for the current thread/context only, so parallel
# extractions using different templates never see each other's labels.
_OVERLAY = ContextVar('sigcare_label_overlay', default=None)


class _SchemaView(Mapping):
    """Read-only view of a schema that includes the active template overlay."""

    def __init__(self, base, key):
        self._base, self._key = base, key

    def _data(self):
        overlay = _OVERLAY.get()
        return overlay[self._key] if overlay else self._base

    def __getitem__(self, item):
        return self._data()[item]

    def __iter__(self):
        return iter(self._data())

    def __len__(self):
        return len(self._data())

    def __repr__(self):
        return repr(self._data())


PATIENT = _SchemaView(BASE_PATIENT, 'patient')
TABLES = _SchemaView(BASE_TABLES, 'tables')


def _merge(base, extra):
    out = list(base)
    for alias in extra or []:
        if isinstance(alias, str) and alias.strip() and norm(alias) not in {norm(a) for a in out}:
            out.append(alias)
    return out


@contextmanager
def label_overlay(patient=None, tables=None):
    """Use extra template aliases inside the block. Unknown fields are ignored."""
    patient, tables = patient or {}, tables or {}
    merged = {
        'patient': {field: _merge(aliases, patient.get(field)) for field, aliases in BASE_PATIENT.items()},
        'tables': {kind: {field: _merge(aliases, (tables.get(kind) or {}).get(field))
                          for field, aliases in schema.items()}
                   for kind, schema in BASE_TABLES.items()},
    }
    token = _OVERLAY.set(merged)
    try:
        yield
    finally:
        _OVERLAY.reset(token)


CRITICAL_FIELDS = {'in_possession_medicines': {'drug_name', 'dose'},
                   # Checked only for the columns the table has: "Dose" or the administration column.
                   'not_in_possession_medicines': {'drug_name', 'dose', 'administration_dose_time_description'},
                   'allergies': {'allergy_or_sensitivity'}}

def norm(s):
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', str(s).casefold())).strip()

def match_score(actual, labels):
    a = norm(actual)
    if not a:
        return 0.0
    scores = []
    for label in labels:
        b = norm(label)
        if a == b:
            return 1.0
        if len(a) >= 5 and len(b) >= 5 and (a in b or b in a):
            scores.append(0.88)
        scores.append(SequenceMatcher(None, a, b).ratio() * 0.82)
    return max(scores, default=0.0)

def map_headers(headers, schema):
    """One-to-one greedy header assignment; avoids mapping 'quantity' to possession quantity."""
    candidates = sorted(((match_score(h, aliases), idx, field)
                         for idx, h in enumerate(headers) for field, aliases in schema.items()), reverse=True)
    mapping, used = {}, set()
    for score, idx, field in candidates:
        if score < 0.72 or idx in used or field in mapping:
            continue
        mapping[field] = idx
        used.add(idx)
    return mapping

def classify(headers, title='', context=''):
    scored = []
    context = norm(context + ' ' + title)
    for kind, schema in TABLES.items():
        mapping = map_headers(headers, schema)
        # Optional columns cannot dilute the recognition score of older layouts.
        required = set(schema) - ({'issuer', 'prescriber', 'dose'} if kind == 'not_in_possession_medicines' else {'end_date'} if kind == 'allergies' else {'prescriber'} if kind == 'in_possession_medicines' else set())
        score = len(required.intersection(mapping)) / max(len(required), 1)
        if kind == 'not_in_possession_medicines' and 'administration_dose_time_description' in mapping:
            score += .16
        if kind == 'in_possession_medicines' and any(f in mapping for f in ('possession_quantity', 'possession_interval')):
            score += .10
        if kind == 'not_in_possession_medicines' and 'issuer' in mapping:
            score += .02
        if kind == 'allergies' and 'end_date' in mapping:
            score += .02
        if kind == 'in_possession_medicines' and ('in possession' in context and 'not in possession' not in context):
            score += 0.12
        if kind == 'not_in_possession_medicines' and ('not in possession' in context or 'non possession' in context):
            score += 0.12
        if kind == 'allergies' and ('allerg' in context or 'sensitivit' in context):
            score += 0.12
        # Avoid choosing an over-generic classification with only 'start date'.
        if kind == 'allergies' and 'allergy_or_sensitivity' not in mapping:
            score -= 0.35
        scored.append((score, kind, mapping))
    return max(scored, key=lambda x: x[0])
