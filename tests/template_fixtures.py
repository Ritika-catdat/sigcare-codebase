"""Synthetic Textract responses with geometry, for template and feedback tests."""
from __future__ import annotations

import itertools

CHAR_W = .0075
LINE_H = .012


class Form:
    def __init__(self):
        self.blocks: list[dict] = []
        self._ids = itertools.count(1)

    def _id(self, prefix):
        return f'{prefix}{next(self._ids)}'

    @staticmethod
    def _geom(left, top, width, height):
        return {'BoundingBox': {'Left': left, 'Top': top, 'Width': width, 'Height': height},
                'Polygon': [{'X': left, 'Y': top}, {'X': left + width, 'Y': top},
                            {'X': left + width, 'Y': top + height}, {'X': left, 'Y': top + height}]}

    def words(self, text, left, top, text_type='PRINTED', conf=99.0):
        ids, x = [], left
        for token in text.split():
            width = CHAR_W * len(token)
            wid = self._id('w')
            self.blocks.append({'BlockType': 'WORD', 'Id': wid, 'Page': 1, 'Text': token, 'TextType': text_type,
                                'Confidence': conf, 'Geometry': self._geom(x, top, width, LINE_H)})
            ids.append(wid)
            x += width + CHAR_W
        return ids, x - CHAR_W

    def line(self, text, left, top, **kw):
        ids, right = self.words(text, left, top, **kw)
        lid = self._id('l')
        self.blocks.append({'BlockType': 'LINE', 'Id': lid, 'Page': 1, 'Text': text, 'Confidence': 99.0,
                            'Geometry': self._geom(left, top, right - left, LINE_H),
                            'Relationships': [{'Type': 'CHILD', 'Ids': ids}]})
        return lid

    def title(self, text, left, top, layout='LAYOUT_TITLE'):
        lid = self.line(text, left, top)
        box = next(b for b in self.blocks if b['Id'] == lid)['Geometry']['BoundingBox']
        self.blocks.append({'BlockType': layout, 'Id': self._id('t'), 'Page': 1, 'Confidence': 99.0,
                            'Geometry': self._geom(box['Left'], box['Top'], box['Width'], box['Height']),
                            'Relationships': [{'Type': 'CHILD', 'Ids': [lid]}]})

    def table(self, headers, rows, left, top, widths=None, row_h=.03):
        widths = widths or [.18] * len(headers)
        cells = []
        for r, values in enumerate([headers] + rows, start=1):
            x = left
            for c, value in enumerate(values, start=1):
                y = top + (r - 1) * row_h
                ids = []
                if value:
                    ids, _ = self.words(value, x + .005, y + .008)
                    # Table words also sit on LINEs in real Textract output.
                    lid = self._id('l')
                    self.blocks.append({'BlockType': 'LINE', 'Id': lid, 'Page': 1, 'Text': value, 'Confidence': 99.0,
                                        'Geometry': self._geom(x + .005, y + .008, CHAR_W * len(value), LINE_H),
                                        'Relationships': [{'Type': 'CHILD', 'Ids': ids}]})
                cid = self._id('c')
                cell = {'BlockType': 'CELL', 'Id': cid, 'Page': 1, 'RowIndex': r, 'ColumnIndex': c,
                        'Confidence': 99.0, 'Geometry': self._geom(x, y, widths[c - 1], row_h),
                        'Relationships': [{'Type': 'CHILD', 'Ids': ids}] if ids else []}
                if r == 1:
                    cell['EntityTypes'] = ['COLUMN_HEADER']
                self.blocks.append(cell)
                cells.append(cid)
                x += widths[c - 1]
        self.blocks.append({'BlockType': 'TABLE', 'Id': self._id('tb'), 'Page': 1, 'Confidence': 99.0,
                            'Geometry': self._geom(left, top, sum(widths), row_h * (len(rows) + 1)),
                            'Relationships': [{'Type': 'CHILD', 'Ids': cells}]})

    def response(self):
        return {'Blocks': self.blocks, 'Pages': 1, 'JobId': 'mock-job'}


def prescription(name='Mr John Smith', dob='19 Dec 1990', prisoner='A1234BC',
                 name_label='Patient Name', dob_label='Date of Birth', prisoner_label='Prisoner Number',
                 drug_header='Drug Name', drugs=(('Paracetamol 500mg tablets', '1 tablet'),),
                 prisoner_below=False, site='HMP Example Healthcare'):
    f = Form()
    f.title(site, .30, .03)
    f.line('Example Road, Exampletown, EX1 2AB', .30, .055)
    f.line(f'{name_label}: {name}', .08, .10)
    f.line(f'{dob_label}: {dob}', .08, .13)
    if prisoner_below:
        f.line(prisoner_label, .08, .16)
        f.line(prisoner, .08, .178)
    else:
        f.line(f'{prisoner_label}: {prisoner}', .08, .16)
    f.title('In Possession Medication', .08, .22, layout='LAYOUT_SECTION_HEADER')
    f.table([drug_header, 'Dose', 'Start Date', 'Days Duration', 'Quantity'],
            [[d, dose, '01 Nov 2026', '28', '28 tablet'] for d, dose in drugs], .08, .25,
            widths=[.26, .14, .14, .14, .14])
    return f.response()


class FakeNova:
    """Stands in for Nova Lite: maps labels by their text."""

    def __init__(self, by_text=None, match=None, fail=False):
        self.by_text = by_text or {}
        self.match = match
        self.fail = fail
        self.map_calls = 0
        self.confirm_calls = 0
        self.last_hints = None

    def confirm_match(self, inventory, candidates):
        from prescription_ocr.templates.nova import NovaError
        self.confirm_calls += 1
        if self.fail:
            raise NovaError('down')
        return (self.match(candidates) if callable(self.match) else self.match), .9

    def map_fields(self, inventory, known=None, corrected_fields=None):
        from prescription_ocr.templates.nova import NovaError, NovaLite
        self.map_calls += 1
        self.last_hints = corrected_fields
        self.last_inventory = inventory
        if self.fail:
            raise NovaError('down')
        answer = {'patient': {}, 'tables': {}}
        for item in inventory:
            target = self.by_text.get(item['text'])
            if not target:
                continue
            if target[0] == 'patient':
                answer['patient'][target[1]] = {'label': item['id'], 'position': target[2] if len(target) > 2 else 'right'}
            else:
                answer['tables'].setdefault(target[1], {})[target[2]] = item['id']
        return NovaLite.validate_mapping(answer, inventory)
