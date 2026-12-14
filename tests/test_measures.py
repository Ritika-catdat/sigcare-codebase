"""Dose, duration and quantity are also delivered as an amount and a unit of measure."""
import pytest

from prescription_ocr.config import Config
from prescription_ocr.coordinates import with_coordinates
from prescription_ocr.document_parser import Document
from prescription_ocr.output_contract import (ALLERGY_FIELDS, IN_FIELDS, NOT_FIELDS, _record, add_measures,
                                              build_output, refresh_measures, split_measure)
from prescription_ocr.prescription_extractor import extract
from template_fixtures import Form


@pytest.mark.parametrize('text, default, expected', [
    ('28 tablet', '', ('28', 'tablet')),
    ('1 tablet', '', ('1', 'tablet')),
    ('1 pack of 250 mls', '', ('1', 'pack of 250 mls')),
    ('250 millilitres', '', ('250', 'millilitres')),
    ('5ml', '', ('5', 'ml')),
    ('2.5 mg', '', ('2.5', 'mg')),
    ('1-2 tablets', '', ('1-2', 'tablets')),
    ('2 tablets at 08:00 and 18:00', '', ('2', 'tablets')),
    ('1 capsule - admin times: 08:00', '', ('1', 'capsule')),
    ('5ml twice daily', '', ('5', 'ml')),
    ('One capsule', '', ('1', 'capsule')),
    ('½ tablet', '', ('0.5', 'tablet')),
    ('28 day(s)', 'days', ('28', 'day(s)')),
    ('28', 'days', ('28', 'days')),
    ('28 day(s) [handwritten: 7]', 'days', ('28', 'day(s)')),
    ('As directed', '', ('', '')),
    ('', 'days', ('', '')),
    (None, '', ('', '')),
])
def test_split_measure(text, default, expected):
    assert split_measure(text, default) == expected


def test_amount_and_unit_follow_their_field():
    record = _record({'drug_name': 'Sertraline 50mg tablets', 'dose': '1 tablet', 'days_duration': '28',
                      'quantity': '28 tablet'}, IN_FIELDS)
    keys = list(record)
    assert keys[keys.index('dose') + 1:keys.index('dose') + 3] == ['Dose_Amount', 'Dose_UoM']
    assert keys[keys.index('days_duration') + 1:keys.index('days_duration') + 3] == ['Duration_Amount', 'Duration_UoM']
    assert keys[keys.index('quantity') + 1:keys.index('quantity') + 3] == ['Quantity_Amount', 'Quantity_UoM']
    assert (record['Dose_Amount'], record['Dose_UoM']) == ('1', 'tablet')
    assert (record['Duration_Amount'], record['Duration_UoM']) == ('28', 'days')
    assert (record['Quantity_Amount'], record['Quantity_UoM']) == ('28', 'tablet')


def test_not_in_possession_dose_falls_back_to_administration_description():
    record = _record({'drug_name': 'Paracetamol 500mg tablets',
                      'administration_dose_time_description': '2 tablets at 08:00 and 18:00',
                      'quantity': '112 tablet'}, NOT_FIELDS)
    assert record['dose'] == ''
    assert (record['Dose_Amount'], record['Dose_UoM']) == ('2', 'tablets')
    assert (record['Duration_Amount'], record['Duration_UoM']) == ('', '')


def test_allergy_rows_have_no_measures():
    assert 'Dose_Amount' not in _record({'allergy_or_sensitivity': 'Penicillin'}, ALLERGY_FIELDS)


def test_measures_follow_a_learned_correction():
    record = add_measures({'drug_name': 'X', 'dose': '1 tablet', 'days_duration': '28', 'quantity': '28 tablet'})
    record['quantity'] = '56 tablet'                      # e.g. a learned OCR fix
    out = refresh_measures({'in_possession': [record], 'not_in_possession': []})
    assert out['in_possession'][0]['Quantity_Amount'] == '56'
    assert list(out['in_possession'][0]).count('Quantity_Amount') == 1


def test_amount_and_unit_are_boxed_on_their_own_words():
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Patient Name: Mr John Smith', .08, .10)
    f.line('Date of Birth: 19 Dec 1990', .08, .13)
    f.line('Prisoner Number: A1234BC', .08, .16)
    f.line('In Possession Medication', .08, .21)
    f.table(['Drug Name', 'Dose', 'Start Date', 'Days Duration', 'Quantity'],
            [['Sertraline 50mg tablets', '1 tablet', '01 Dec 2026', '28', '28 tablet']], .08, .25,
            widths=[.26, .14, .14, .14, .14])
    response = f.response()
    source = {'prescription_id': 'job-001', 'bucket': 'b', 'key': 'p.pdf', 'prescription_number': 1}
    internal = extract(response, source, Config())
    doc = Document(response)
    plain = build_output(internal, doc, internal['extraction_metadata']['handwriting'], source, 'b', 'k')
    row = with_coordinates(plain, internal, doc)['in_possession'][0]
    assert row['Quantity_Amount']['value'] == '28' and row['Quantity_UoM']['value'] == 'tablet'
    amount, unit = (row[k]['coordinates'][0]['points'] for k in ('Quantity_Amount', 'Quantity_UoM'))
    assert amount[1]['x'] < unit[0]['x']                  # "28" sits left of "tablet", each boxed alone
    # A unit that is not printed ("days" for a bare number) is boxed on the duration it comes from.
    assert row['Duration_UoM']['value'] == 'days' and row['Duration_UoM']['coordinates']
