"""Label inventory and layout fingerprint of a prescription page.

A template is identified by its printed labels (form keys, table column headers,
section titles, "Label:" text) and where they sit on the page.

No personal data goes into a template (UK GDPR data minimisation). A text is never
kept as a label when it:
  * contains a digit or "@" (dates, NHS/prisoner numbers, phone numbers, emails);
  * contains a title or salutation (Mr, Mrs, Dr, ...), as names do;
  * equals, or (two words or more) appears inside, any value on the same page
    (form values, text after a colon, table body cells);
  * is a section title without any form vocabulary ("John Smith" printed as a heading).
Values themselves are never collected.
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics
from difflib import SequenceMatcher

from ..schemas import PATIENT, TABLES, match_score, norm

MAX_LABEL_CHARS = 60
TITLE_TYPES = {'LAYOUT_TITLE', 'LAYOUT_SECTION_HEADER'}
_DIGIT = re.compile(r'\d')
_ALL_ALIASES = [a for aliases in PATIENT.values() for a in aliases] + \
               [a for schema in TABLES.values() for aliases in schema.values() for a in aliases]
SALUTATIONS = {'mr', 'mrs', 'ms', 'miss', 'mx', 'master', 'dr', 'prof', 'professor', 'sir', 'dame',
               'lady', 'lord', 'rev', 'revd', 'fr', 'sr'}
# A section title is kept only if it names a part of the form or the service.
FORM_VOCABULARY = {w for a in _ALL_ALIASES for w in norm(a).split() if len(w) > 2} | {
    'medication', 'medications', 'medicine', 'medicines', 'possession', 'allergy', 'allergies',
    'sensitivities', 'prescription', 'prescriptions', 'prescribing', 'chart', 'record', 'records',
    'details', 'summary', 'information', 'patient', 'healthcare', 'health', 'care', 'nhs', 'hmp',
    'hmyoi', 'yoi', 'prison', 'service', 'services', 'pharmacy', 'clinic', 'practice', 'surgery',
    'trust', 'centre', 'center', 'unit', 'administration', 'current', 'repeat', 'acute', 'notes',
    'signature', 'authorisation', 'authorization', 'clinician', 'prescriber'}


def page_values(doc) -> set[str]:
    """Normalised value texts on the page: form values, text after a colon, table body cells."""
    values = set()
    for pair in doc.form_pairs():
        if pair['value'].strip():
            values.add(norm(pair['value']))
    for line in doc.lines():
        text = line.get('Text', '')
        if ':' in text and text.split(':', 1)[1].strip():
            values.add(norm(text.split(':', 1)[1]))
    for table in doc.tables:
        grid = doc.table_grid(table)
        if not grid:
            continue
        first = min(r for r, _ in grid)
        for (r, _c), cell in grid.items():
            if cell.text and r != first and not cell.is_header:
                values.add(norm(cell.text.split(':', 1)[1] if ':' in cell.text else cell.text))
    return {v for v in values if v}


def is_personal(text: str, values: set[str] | None = None) -> bool:
    """True when a text could identify a person and must not be stored as a label."""
    t = _clean(text)
    if _DIGIT.search(t) or '@' in t:
        return True
    words = norm(t).split()
    if any(w in SALUTATIONS for w in words):
        return True
    n = ' '.join(words)
    for value in values or ():
        if n == value or (len(words) >= 2 and f' {n} ' in f' {value} '):
            return True
    return False


def _clean(text: str) -> str:
    return ' '.join(str(text or '').split()).strip(' :;-')


def _labelish(text: str) -> bool:
    t = _clean(text)
    return (2 <= len(t) <= MAX_LABEL_CHARS and not _DIGIT.search(t)
            and sum(ch.isalpha() for ch in t) >= 2 and len(t.split()) <= 7)


def _known(text: str) -> bool:
    return match_score(text, _ALL_ALIASES) >= .72


def _box(doc, block) -> list[float]:
    b = doc.reading_box(block) if isinstance(block, dict) else block
    return [round(b.get('Left', 0), 4), round(b.get('Top', 0), 4),
            round(b.get('Width', 0), 4), round(b.get('Height', 0), 4)]


def label_inventory(doc) -> list[dict]:
    """Labels on the page, in reading order, each with a short id (L1, L2, ...)."""
    found: list[dict] = []
    values = page_values(doc)

    def add(text, kind, page, box, **extra):
        text = _clean(text)
        if not _labelish(text) or is_personal(text, values):
            return
        if kind == 'title' and not set(norm(text).split()) & FORM_VOCABULARY:
            return
        found.append({'text': text, 'norm': norm(text), 'kind': kind, 'page': page, 'box': box, **extra})

    # Form keys from Textract FORMS ("Patient name", "DOB").
    for pair in doc.form_pairs():
        add(pair['key'], 'form_key', pair['page'], _box(doc, pair['key_block']))

    # Section titles from Textract LAYOUT ("In Possession Medication").
    for block in doc.blocks:
        if block.get('BlockType') in TITLE_TYPES:
            add(doc.text_of(block) or ' '.join(doc.text_of(doc.index[i]) for i in doc.related(block, 'CHILD')
                                                if i in doc.index),
                'title', block.get('Page', 1), _box(doc, block))

    # Inline labels: the text before a colon on a printed line ("Prisoner No: A1234BC").
    # The box covers the label words only, so the value beside it is never inside it.
    for line in doc.lines():
        text = line.get('Text', '')
        if ':' in text:
            label, _, rest = text.partition(':')
            words, label_words = doc.in_reading_order(doc.child_words(line)), []
            for w in words:
                label_words.append(w)
                if ':' in w.get('Text', ''):
                    break
            boxes = [doc.reading_box(w) for w in label_words] or [doc.reading_box(line)]
            left = min(b.get('Left', 0) for b in boxes)
            top = min(b.get('Top', 0) for b in boxes)
            right = max(b.get('Left', 0) + b.get('Width', 0) for b in boxes)
            bottom = max(b.get('Top', 0) + b.get('Height', 0) for b in boxes)
            add(label, 'inline_label', line.get('Page', 1),
                [round(left, 4), round(top, 4), round(right - left, 4), round(bottom - top, 4)],
                has_value=bool(rest.strip()), line_id=line.get('Id'))

    # Table labels: header rows, cells Textract marked as column headers, "Label:" cells
    # and cells that read as a known label. Value cells are never collected.
    from ..medication_table_extractor import header_for  # local import: avoids a cycle
    for t_index, table in enumerate(doc.tables):
        grid = doc.table_grid(table)
        if not grid:
            continue
        title = ' '.join(doc.text_of(doc.index[i]) for i in doc.related(table, 'TABLE_TITLE') if i in doc.index)
        try:
            context = ' '.join(l.get('Text', '') for l in doc.adjacent_lines(table))
        except Exception:
            context = ''
        score, kind, _mapping, header_row = header_for(grid, title, context)
        for (r, c), cell in sorted(grid.items()):
            if not cell.text:
                continue
            is_header_row = score >= .45 and r == header_row
            if is_header_row or cell.is_header:
                add(cell.text, 'column_header', cell.page, _box(doc, cell.bbox or {}),
                    table=t_index, col=c, table_kind=kind if score >= .45 else None)
            elif ':' in cell.text:
                add(cell.text.split(':', 1)[0], 'cell_label', cell.page, _box(doc, cell.bbox or {}), table=t_index, col=c)
            elif _known(cell.text):
                add(cell.text, 'cell_label', cell.page, _box(doc, cell.bbox or {}), table=t_index, col=c)

    # One entry per label text and position; ids in reading order.
    seen, out = set(), []
    for item in sorted(found, key=lambda x: (x['page'], x['box'][1], x['box'][0])):
        key = (item['norm'], item['page'], round(item['box'][0], 2), round(item['box'][1], 2))
        if key in seen:
            continue
        seen.add(key)
        out.append({**item, 'id': f'L{len(out) + 1}'})
    return out


def label_key(text: str) -> str:
    """A label's text for comparison: OCR often drops or adds spaces ("Startdate",
    "Prescriber name"), so letters and digits only."""
    return norm(text).replace(' ', '')


def site_key(name: str | None) -> str:
    """The establishment a form comes from, for keeping templates per site ("" = unknown).
    Templates are per layout AND per site: the same printed form used by two prisons is
    two templates. A misread site of a few characters ("&D") counts as unknown.

    A site line that could identify a person (a title, digits, "@") is kept only as a
    one-way hash ("sha:..."), so templates never hold personal data."""
    key = label_key(name or '')
    if sum(ch.isalpha() for ch in key) < 4:
        return ''
    if is_personal(name):
        return 'sha:' + hashlib.sha256(key.encode()).hexdigest()[:24]
    return key


def site_name(name: str | None) -> str | None:
    """The site as stored in a template for people to read, or None (unknown or personal)."""
    key = site_key(name)
    return _clean(name) if key and not key.startswith('sha:') else None


def same_site(a: str, b: str) -> bool:
    """Same establishment, tolerating a misread character or two in the site line."""
    if not a or not b or a.startswith('sha:') or b.startswith('sha:'):
        return a == b
    return a == b or SequenceMatcher(None, a, b).ratio() >= .9


def layout_hash(inventory: list[dict], site: str = '') -> str:
    """Stable hash of the site and the set of label texts; identical forms of one site share it."""
    texts = sorted({label_key(i['norm']) for i in inventory})
    return hashlib.sha256('\n'.join([f'site={site}', *texts]).encode()).hexdigest()[:32]


def _centre(box):
    return box[0] + box[2] / 2, box[1] + box[3] / 2


# Weights of the three parts of the similarity score.
FORM_WEIGHT, TABLE_WEIGHT, POSITION_WEIGHT = .55, .30, .15
# A shared label scores 0 for position once it sits this far (share of the page) from where
# the rest of the form says it should be.
POSITION_TOLERANCE = .15
# How much one scan may be zoomed against another and still be the same form.
MIN_SCALE, MAX_SCALE = .8, 1.25


def _parts(inventory: list[dict]) -> tuple[dict[str, dict], dict[str, set[str]]]:
    """Form labels (key -> first item) and column headings per table kind."""
    form: dict[str, dict] = {}
    tables: dict[str, set[str]] = {}
    for item in inventory:
        key = label_key(item.get('norm') or item.get('text') or '')
        if not key:
            continue
        if item.get('kind') == 'column_header':
            tables.setdefault(item.get('table_kind') or 'other', set()).add(key)
        else:
            form.setdefault(key, item)
    return form, tables


def _jaccard(x: set, y: set) -> float | None:
    return len(x & y) / len(x | y) if x | y else None


def similarity(a: list[dict], b: list[dict]) -> float:
    """0..1: how alike two pages' printed forms are.

    The same form carries different tables from one prescription to the next (in
    possession, not in possession, allergies), so the page is compared in parts:
      * form labels: the patient block, signatures, boxes (55%);
      * column headings, table by table, for the tables both pages have (30%);
      * where the shared form labels sit relative to each other (15%): see _position.
    A table only one page has does not count against the match. Labels compare without
    spaces, so OCR's "Startdate" is "Start date". A part neither page has is left out.
    """
    if not a or not b:
        return 0.0
    form_a, tables_a = _parts(a)
    form_b, tables_b = _parts(b)
    form = _jaccard(set(form_a), set(form_b))
    shared = sorted(set(tables_a) & set(tables_b))
    table = sum(_jaccard(tables_a[k], tables_b[k]) for k in shared) / len(shared) if shared else None
    if not form and not table:
        return 0.0
    position = _position(form_a, form_b, set(form_a) & set(form_b))
    parts = [(w, v) for w, v in ((FORM_WEIGHT, form), (TABLE_WEIGHT, table), (POSITION_WEIGHT, position))
             if v is not None]
    return round(sum(w * v for w, v in parts) / sum(w for w, _ in parts), 4)


def _fit_axis(src: list[float], dst: list[float]) -> tuple[float, float]:
    """dst ~ scale * src + shift along one axis. The scale is a least-squares fit about the
    means, kept within MIN_SCALE-MAX_SCALE (a scan zoomed a little, not a different form); the
    shift is the median, so a few labels that moved do not drag the rest out of line."""
    ms, md = sum(src) / len(src), sum(dst) / len(dst)
    spread = sum((s - ms) ** 2 for s in src)
    scale = 1.0
    if spread >= 1e-4:                  # labels in one column or row say nothing about zoom
        scale = sum((s - ms) * (d - md) for s, d in zip(src, dst)) / spread
        scale = min(MAX_SCALE, max(MIN_SCALE, scale))
    return scale, statistics.median(d - scale * s for s, d in zip(src, dst))


def _position(form_a: dict[str, dict], form_b: dict[str, dict], common: set[str]) -> float | None:
    """0..1: how alike the arrangement of the shared form labels is, wherever it sits on the page.

    Positions are relative, not absolute: the labels of one page are first lined up with the
    other's (the shift and zoom that fit them best), and only then is each label's distance to
    its counterpart measured. A scan that is offset, cropped or zoomed differently therefore
    scores as the same form; labels that are arranged differently still do not line up.
    Labels are lined up page by page (a footer may fall on page 2 of a longer prescription);
    a page with a single shared label has nothing to compare it with and is left out.
    None when no page has two shared labels."""
    groups: dict[tuple, list[str]] = {}
    for key in sorted(common):
        groups.setdefault((form_a[key].get('page', 1), form_b[key].get('page', 1)), []).append(key)
    scores = []
    for keys in groups.values():
        if len(keys) < 2:
            continue
        ca = [_centre(form_a[k]['box']) for k in keys]
        cb = [_centre(form_b[k]['box']) for k in keys]
        sx, tx = _fit_axis([x for x, _ in ca], [x for x, _ in cb])
        sy, ty = _fit_axis([y for _, y in ca], [y for _, y in cb])
        for (ax, ay), (bx, by) in zip(ca, cb):
            off = math.hypot(sx * ax + tx - bx, sy * ay + ty - by)
            scores.append(max(0.0, 1 - off / POSITION_TOLERANCE))
    return sum(scores) / len(scores) if scores else None


def compact(inventory: list[dict]) -> list[dict]:
    """The form stored in a template: no runtime-only keys."""
    keep = ('id', 'text', 'norm', 'kind', 'page', 'box', 'table', 'col', 'table_kind')
    return [{k: item[k] for k in keep if k in item and item[k] is not None} for item in inventory]
