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

Everything else (confidences, counts, review flags, file names, locations) stays a plain
value. Inside SigCare the contract stays plain: review rules, learned rules, the ledger and
the feedback comparison never see coordinates; strip_coordinates() undoes the wrapping for
approved records sent back by the application.
"""
from __future__ import annotations

from typing import Any

from .output_contract import ALLERGY_FIELDS, IN_FIELDS, NOT_FIELDS, note_groups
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
            geometry = block.get('Geometry') or {}
            if geometry.get('BoundingBox'):
                items.append({'page': block.get('Page') or p.get('page') or 1, 'box': geometry['BoundingBox'],
                              'polygon': geometry.get('Polygon') or [], 'text': block.get('Text', '')})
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
            record = dict(record)
            for name in fields:
                if name in record:
                    record[name] = located(record[name], _coordinates(doc, provenance.get(name), record[name]))
            records.append(record)
        out[section] = records
    groups = note_groups(doc, (internal.get('extraction_metadata') or {}).get('handwriting') or {}) \
        if doc is not None and internal else []
    notes = []
    for index, note in enumerate(out.get('hand_written_notes') or []):
        note = dict(note)
        if NOTE_FIELD in note:
            words = []
            if index < len(groups):
                words = [{'page': w.get('Page') or 1, 'box': (w.get('Geometry') or {}).get('BoundingBox') or {},
                          'polygon': (w.get('Geometry') or {}).get('Polygon') or [], 'text': w.get('Text', '')}
                         for w in groups[index][1] if (w.get('Geometry') or {}).get('BoundingBox')]
            note[NOTE_FIELD] = located(note[NOTE_FIELD], regions(words) if words else [])
        notes.append(note)
    out['hand_written_notes'] = notes
    return out
