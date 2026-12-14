"""Where each extracted value sits on the page.

The delivered prescription JSON gives every extracted value with its position:

    "patient_name": {"value": "Mr John Smith",
                     "coordinates": [{"page": 1, "points": [{"x": 0.21, "y": 0.14}, {"x": 0.48, "y": 0.14},
                                                             {"x": 0.48, "y": 0.16}, {"x": 0.21, "y": 0.16}]}]}

* points: the 4 corners of the value (top-left, top-right, bottom-right, bottom-left) as
  fractions of the page (0-1, Textract's own scale: x across, y down). For a value on one
  printed line the corners follow the text, so a slightly rotated scan gives a slightly
  rotated box; a value over several lines gets the box around all of them.
* page: the page of the split prescription PDF (prescription_location), from 1.
* coordinates is a list: one entry per page, so a table row continued on the next page
  has two; it is [] when the value is empty or its position is unknown.
* Only the words of the value are boxed, not its printed label ("Patient name:"). Parts of
  a value (first_name, city, postcode) are boxed on their own words; transformed values
  (date_of_birth_transformed) take the position of the date they come from.

Each review reason is delivered the same way, {"value": "<reason>", "coordinates": [...]},
pointing at what it is about: the record, field, handwritten note, table or low-confidence
line (several boxes when it concerns several places; [] when it concerns the prescription
as a whole, e.g. a missing field or a new template).

Everything else (confidences, counts, flag_for_review, file names, locations) stays a plain
value. Inside SigCare the contract stays plain: review rules, learned rules, the ledger and
the feedback comparison never see coordinates; strip_coordinates() undoes the wrapping for
approved records sent back by the application.
"""
from __future__ import annotations

import re
from typing import Any

from .output_contract import (ALLERGY_FIELDS, IN_FIELDS, MEASURES, NOT_FIELDS, OTHER_COLUMNS, OTHER_HEADER,
                              OTHER_VALUE, measure_source, note_groups)
from .schemas import norm

# Top-level values that are read from the page, and the extraction field they come from.
#   (source, path, name of the output field whose text selects the words)
TOP_FIELDS = {
    'site_name': ('provider', 'name', 'site_name'),
    'address': ('provider', 'address', 'address'),
    'address_line_1': ('provider', 'name', 'address_line_1'),
    'address_line_2': ('provider', 'address', 'address_line_2'),
    'address_line_3': ('provider', 'address', 'address_line_3'),
    'city': ('provider', 'address', 'city'),
    'county': ('provider', 'address', 'county'),
    'postcode': ('provider', 'address', 'postcode'),
    'patient_name': ('patient', 'name', 'patient_name'),
    'salutation': ('patient', 'name', 'salutation'),
    'first_name': ('patient', 'name', 'first_name'),
    'middle_name': ('patient', 'name', 'middle_name'),
    'last_name': ('patient', 'name', 'last_name'),
    'date_of_birth': ('patient', 'date_of_birth', 'date_of_birth'),
    'date_of_birth_transformed': ('patient', 'date_of_birth', 'date_of_birth'),
    'prisoner_number': ('patient', 'prisoner_number', 'prisoner_number'),
    'prescription_date': ('prescription_date', None, 'prescription_date'),
    'prescription_date_transformed': ('prescription_date', None, 'prescription_date'),
}
SECTIONS = {'in_possession': ('in_possession_medicines', IN_FIELDS),
            'not_in_possession': ('not_in_possession_medicines', NOT_FIELDS),
            'allergy': ('allergies', ALLERGY_FIELDS)}
NOTE_FIELD = 'note'


def located(value: Any, coordinates: list | None = None) -> dict:
    return {'value': value, 'coordinates': coordinates or []}


def _is_located(obj: Any) -> bool:
    return isinstance(obj, dict) and 'value' in obj and set(obj) <= {'value', 'coordinates'}


def strip_coordinates(obj: Any) -> Any:
    """The plain contract from a delivered (or approved) record: {"value", "coordinates"} -> value."""
    if _is_located(obj):
        return strip_coordinates(obj['value'])
    if isinstance(obj, dict):
        return {k: strip_coordinates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [strip_coordinates(v) for v in obj]
    return obj


# --------------------------------------------------------------------------- geometry
def _provenances(prov: Any) -> list[dict]:
    if not isinstance(prov, dict):
        return []
    if 'components' in prov:
        return [p for part in prov['components'] for p in _provenances(part)]
    return [prov]


def _items(doc, prov) -> list[dict]:
    """Words (or, failing that, blocks) a value was read from: page, box, polygon, text."""
    items = []
    for p in _provenances(prov):
        words = [doc.index[i] for i in p.get('word_ids') or [] if i in doc.index]
        blocks = words or [doc.index[b['block_id']] for b in p.get('bounding_boxes') or []
                           if b.get('block_id') in doc.index]
        for block in blocks:
            item = _word_item(doc, block, p.get('page'))
            if item:
                items.append(item)
    return items


def _select(items: list[dict], value: str) -> list[dict]:
    """The words of the value itself, not its label; all of them when none match by text
    (e.g. a value a learned rule corrected)."""
    tokens = set(norm(value).split())
    if not tokens:
        return []
    chosen = [i for i in items if norm(i['text']).split() and set(norm(i['text']).split()) <= tokens]
    return chosen or items


def _point(x: float, y: float) -> dict:
    return {'x': round(min(max(x, 0.0), 1.0), 4), 'y': round(min(max(y, 0.0), 1.0), 4)}


def _corners(words: list[dict]) -> list[dict]:
    boxes = [w['box'] for w in words]
    left = min(b.get('Left', 0) for b in boxes)
    top = min(b.get('Top', 0) for b in boxes)
    right = max(b.get('Left', 0) + b.get('Width', 0) for b in boxes)
    bottom = max(b.get('Top', 0) + b.get('Height', 0) for b in boxes)
    height = min(b.get('Height', 0) for b in boxes)
    one_line = (max(b.get('Top', 0) for b in boxes) - top) < max(height, 1e-6) * .6
    ordered = sorted(words, key=lambda w: w['box'].get('Left', 0))
    first, last = ordered[0]['polygon'], ordered[-1]['polygon']
    if one_line and len(first) == 4 and len(last) == 4:
        # Textract polygons run top-left, top-right, bottom-right, bottom-left: follow the text.
        corners = [first[0], last[1], last[2], first[3]]
        return [_point(c.get('X', 0), c.get('Y', 0)) for c in corners]
    return [_point(left, top), _point(right, top), _point(right, bottom), _point(left, bottom)]


def regions(words: list[dict]) -> list[dict]:
    by_page: dict[int, list[dict]] = {}
    for w in words:
        by_page.setdefault(int(w['page']), []).append(w)
    return [{'page': page, 'points': _corners(ws)} for page, ws in sorted(by_page.items())]


def _coordinates(doc, prov, value) -> list[dict]:
    if doc is None or not str(value or '').strip():
        return []
    return regions(_select(_items(doc, prov), str(value)))


# --------------------------------------------------------------------------- contract
def _top_source(internal: dict, source: str, path: str | None):
    if source == 'prescription_date':
        return (internal.get('prescription_date') or {}).get('provenance')
    return ((internal.get(source) or {}).get(path) or {}).get('provenance')


def with_coordinates(output: dict, internal: dict | None = None, doc=None) -> dict:
    """The delivered prescription JSON: each extracted value as {"value", "coordinates"}.

    output: the plain contract (build_output / failed_output, after learned rules);
    internal and doc: the extraction and Textract document it came from (None for a
    prescription whose extraction failed: every value then has no coordinates).
    """
    internal = internal or {}
    out = dict(output)
    for name, (source, path, selector) in TOP_FIELDS.items():
        if name in out:
            prov = _top_source(internal, source, path) if internal else None
            out[name] = located(out[name], _coordinates(doc, prov, output.get(selector)))
    for section, (kind, fields) in SECTIONS.items():
        rows = internal.get(kind) or []
        records = []
        for index, record in enumerate(out.get(section) or []):
            provenance = (rows[index].get('_provenance') or {}) if index < len(rows) else {}
            plain = record
            record = dict(record)
            for name in fields:
                if name in record:
                    record[name] = located(record[name], _coordinates(doc, provenance.get(name), record[name]))
            # Amount and unit: the words they were read from, inside their source field.
            for source, *keys in MEASURES:
                prov = provenance.get(measure_source(plain, source))
                for key in keys:
                    if key in record:
                        record[key] = located(record[key], _coordinates(doc, prov, record[key]))
            if OTHER_COLUMNS in record:
                others = (rows[index].get('_other_provenance') or {}) if index < len(rows) else {}
                record[OTHER_COLUMNS] = [
                    {**column, OTHER_VALUE: located(column.get(OTHER_VALUE),
                                                    _coordinates(doc, others.get(column.get(OTHER_HEADER)),
                                                                 column.get(OTHER_VALUE)))}
                    for column in record[OTHER_COLUMNS]]
            records.append(record)
        out[section] = records
    groups = note_groups(doc, (internal.get('extraction_metadata') or {}).get('handwriting') or {}) \
        if doc is not None and internal else []
    notes = []
    for index, note in enumerate(out.get('hand_written_notes') or []):
        note = dict(note)
        if NOTE_FIELD in note:
            words = [_word_item(doc, w) for w in groups[index][1]] if index < len(groups) else []
            note[NOTE_FIELD] = located(note[NOTE_FIELD], regions([w for w in words if w]))
        notes.append(note)
    out['hand_written_notes'] = notes
    if 'review_reason' in out:
        context = {'doc': doc, 'internal': internal, 'out': out}
        out['review_reason'] = [located(reason, reason_coordinates(str(reason), context))
                                for reason in output.get('review_reason') or []]
    return out


def _upright(rotation: int, x: float, y: float) -> tuple[float, float]:
    """A point of the scanned image on the page turned the right way up (as
    Document.reading_box turns boxes)."""
    if rotation == 90:
        return y, 1 - x
    if rotation == 180:
        return 1 - x, 1 - y
    if rotation == 270:
        return 1 - y, x
    return x, y


def _word_item(doc, word: dict, page: int | None = None) -> dict | None:
    """A word's page, box, polygon and text, on the upright page.

    Textract gives positions on the image as scanned. A page scanned sideways or upside
    down is shown the right way up, so its positions are turned to match the page as
    it is read; otherwise the box would land on another part of the page."""
    geometry = word.get('Geometry') or {}
    if not geometry.get('BoundingBox'):
        return None
    page = word.get('Page') or page or 1
    rotation = doc.page_rotation(page) if doc is not None and hasattr(doc, 'page_rotation') else 0
    polygon = []
    for point in geometry.get('Polygon') or []:
        x, y = _upright(rotation, point.get('X', 0), point.get('Y', 0))
        polygon.append({'X': x, 'Y': y})
    box = doc.reading_box(word) if rotation else geometry['BoundingBox']
    return {'page': page, 'box': box, 'polygon': polygon, 'text': word.get('Text', '')}


# --------------------------------------------------------------------------- review reasons
# Where each review reason points on the page. A reason may have several boxes (one per
# field, line or table); a reason about the whole prescription (missing fields, template
# review, Textract warnings) has none.
RECORD_REASON = re.compile(r'^(in_possession|not_in_possession|allergy) record (\d+): (.*)$')
ROW_REASON = re.compile(r'^(in_possession_medicines|not_in_possession_medicines|allergies) page (\d+) row (\d+): (.*)$')
UNCLASSIFIED_TABLE = re.compile(r'^Unclassified table on page \d+ \(block ([^)]+)\)$')
HANDWRITTEN_TABLES = re.compile(r'^Fully handwritten table\(s\) excluded: (.*)$')
LOW_CONFIDENCE = 90.0


def _field_coordinates(doc, row: dict, name: str) -> list[dict]:
    return _coordinates(doc, (row.get('_provenance') or {}).get(name), row.get(name))


def _row_coordinates(doc, row: dict) -> list[dict]:
    """The whole record: every word of every field, one box per page."""
    items = []
    for name, prov in (row.get('_provenance') or {}).items():
        if row.get(name) not in (None, ''):
            items += _select(_items(doc, prov), str(row.get(name)))
    return regions(items)


def _block_coordinates(doc, block_id: str) -> list[dict]:
    block = doc.index.get(block_id.strip()) if doc is not None else None
    item = _word_item(doc, block) if block else None
    return regions([item]) if item else []


def reason_coordinates(reason: str, context: dict) -> list[dict]:
    doc, internal, out = context['doc'], context['internal'] or {}, context['out']
    if doc is None or not internal:
        return []
    match = RECORD_REASON.match(reason)
    if match:
        section, index, text = match.group(1), int(match.group(2)) - 1, match.group(3)
        rows = internal.get(SECTIONS[section][0]) or []
        if not 0 <= index < len(rows):
            return []
        if text.startswith('medication notes'):
            return _field_coordinates(doc, rows[index], 'medication_notes')
        if text.startswith('script notes'):
            return _field_coordinates(doc, rows[index], 'script_notes')
        return _row_coordinates(doc, rows[index])
    match = ROW_REASON.match(reason)
    if match:
        kind, page, row_no, text = match.group(1), int(match.group(2)), int(match.group(3)), match.group(4)
        row = next((r for r in internal.get(kind) or []
                    if (r.get('_source') or {}).get('page') == page and (r.get('_source') or {}).get('row') == row_no),
                   None)
        if row is None:
            return []
        fields = SECTIONS[{'in_possession_medicines': 'in_possession', 'not_in_possession_medicines': 'not_in_possession',
                           'allergies': 'allergy'}[kind]][1]
        named = [f for f in fields if re.search(rf'\b{f}\b', text)]
        if text.startswith('Missing critical fields') or not named:
            return _row_coordinates(doc, row)
        boxes = [c for f in named for c in _field_coordinates(doc, row, f)]
        return boxes or _row_coordinates(doc, row)
    match = UNCLASSIFIED_TABLE.match(reason)
    if match:
        return _block_coordinates(doc, match.group(1))
    match = HANDWRITTEN_TABLES.match(reason)
    if match:
        return [c for tid in match.group(1).split(',') for c in _block_coordinates(doc, tid)]
    if reason == 'Handwritten notes present':
        return [c for note in out.get('hand_written_notes') or []
                for c in (note.get(NOTE_FIELD) or {}).get('coordinates') or []]
    if reason.startswith('Identification OCR confidence'):
        return [c for name in ('patient_name', 'date_of_birth', 'prisoner_number')
                for c in (out.get(name) or {}).get('coordinates') or []]
    if reason.startswith('Overall OCR confidence below'):
        boxes = []
        for line in doc.lines():
            low = [_word_item(doc, w) for w in doc.child_words(line)
                   if isinstance(w.get('Confidence'), (int, float)) and w['Confidence'] < LOW_CONFIDENCE]
            boxes += regions([w for w in low if w])
        return boxes
    return []
