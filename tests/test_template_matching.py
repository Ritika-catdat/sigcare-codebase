"""Template matching: one template per form layout per site.

The label lists below are the printed labels of real SystmOne prescriptions (HMP Winchester,
HMP/YOI Forest Bank), as SigCare read them on 2026-11-30. The same form came out as four
templates because pages carry different tables and OCR merges words ("Startdate").
"""
import copy

import pytest

from prescription_ocr.schemas import norm
from prescription_ocr.templates.fingerprint import label_key, layout_hash, same_site, similarity, site_key, site_name
from template_fixtures import prescription
from test_templates_feedback import engine, run

PATIENT_BLOCK = ['Patient name', 'Date of birth', 'Patient age', 'Prisoner number', 'Wing', 'Landing', 'Cell',
                 'Clinically screened by', 'Dispensed by', 'Checked by', 'Printed by', 'Telephone',
                 'Medication Possession Status']
IN_POSSESSION = ['Drug name', 'Dose', 'Script Notes', 'Start date', 'Days duration', 'Quantity',
                 'Medication type', 'Possession quantity', 'Possession interval', 'Medication notes',
                 'Prescriber name']
NOT_IN_POSSESSION = ['Drug name', 'Administration dose / time description', 'Start date', 'End date',
                     'Days duration', 'Quantity', 'Issuer', 'Medication notes', 'Prescriber name', 'Prescriber']
ALLERGY = ['Start date', 'End date', 'Allergy or Sensitivity']


def inventory(form, tables, shift=0.0):
    """form: label texts; tables: [(table_kind, headers)]. Positions like a real page."""
    items = [{'text': t, 'norm': norm(t), 'kind': 'form_key', 'page': 1, 'box': [.08, .08 + i * .02, .1, .015]}
             for i, t in enumerate(form)]
    top = .40 + shift
    for n, (kind, headers) in enumerate(tables):
        items += [{'text': h, 'norm': norm(h), 'kind': 'column_header', 'page': 1, 'table': n, 'col': c,
                   'table_kind': kind, 'box': [.05 + c * .08, top, .07, .015]} for c, h in enumerate(headers)]
        top += .2
    return items


def test_same_form_with_different_tables_matches_strongly():
    ip_only = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    nip_and_allergy = inventory(PATIENT_BLOCK, [('not_in_possession_medicines', NOT_IN_POSSESSION),
                                                ('allergies', ALLERGY)], shift=.05)
    ip_and_allergy = inventory(PATIENT_BLOCK[:-1], [('allergies', ALLERGY), ('in_possession_medicines', IN_POSSESSION)])
    # Before: whole-page label overlap put these at 0.40-0.59, under the 0.60 cut-off.
    assert similarity(ip_only, nip_and_allergy) >= .85
    assert similarity(ip_only, ip_and_allergy) >= .85
    assert similarity(nip_and_allergy, ip_and_allergy) >= .85


def test_ocr_spacing_does_not_make_a_new_label():
    merged = [h.replace(' ', '') if h in ('Start date', 'Medication type', 'Prescriber name') else h
              for h in IN_POSSESSION]
    clean = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    ocr = inventory(PATIENT_BLOCK, [('in_possession_medicines', merged)])
    assert label_key('Startdate') == label_key('Start date')
    assert similarity(clean, ocr) == 1.0
    assert layout_hash(clean, 'hmpwinchester') == layout_hash(ocr, 'hmpwinchester')


def test_a_different_kind_of_page_does_not_match():
    prescription_page = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    # Gatwick page 10: an administration grid ("Take", "interval", a row of "Date" boxes).
    chart = inventory(['Patient name', 'Dose', 'Take', 'interval', 'Date'],
                      [('in_possession_medicines', IN_POSSESSION)])
    assert similarity(prescription_page, chart) < .60


def moved(items, dx=0.0, dy=0.0, zoom=1.0, page=None):
    """The same page scanned offset and/or zoomed (and, with page, printed on another page)."""
    out = copy.deepcopy(items)
    for item in out:
        x, y, w, h = item['box']
        item['box'] = [x * zoom + dx, y * zoom + dy, w * zoom, h * zoom]
        if page:
            item['page'] = page
    return out


def rearranged(items, order):
    """The same labels, printed in another order down the page."""
    out = copy.deepcopy(items)
    form = [i for i in out if i['kind'] == 'form_key']
    tops = [i['box'][1] for i in form]
    for item, top in zip(form, order(tops)):
        item['box'][1] = top
    return out


@pytest.mark.parametrize('dx,dy,zoom', [(0, .05, 1), (.03, .10, 1), (0, .20, 1), (.02, .04, .9), (0, 0, 1.15)])
def test_an_offset_or_zoomed_scan_of_the_same_form_matches_fully(dx, dy, zoom):
    page = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    # Positions are compared relative to each other: before, a 10% offset scored 0.90 and 20% 0.85.
    assert similarity(page, moved(page, dx, dy, zoom)) == 1.0


def test_an_offset_scan_with_a_missing_label_stays_a_strong_match():
    page = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    other = moved(inventory(PATIENT_BLOCK[:-1], [('in_possession_medicines', IN_POSSESSION)]), dy=.12)
    assert similarity(page, other) >= .85            # was 0.84 with absolute positions: under 0.85, so a Nova call


@pytest.mark.parametrize('order', [lambda t: t[::-1], lambda t: t[6:] + t[:6]])
def test_labels_arranged_differently_still_lose_the_position_score(order):
    page = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    other = rearranged(page, order)
    assert similarity(page, other) < .95
    assert similarity(page, other) < similarity(page, moved(page, dy=.2))


def test_labels_are_lined_up_page_by_page():
    page = inventory(PATIENT_BLOCK, [('in_possession_medicines', IN_POSSESSION)])
    # The same form, its patient block printed on page 2 of a longer prescription.
    assert similarity(page, moved(page, dy=.3, page=2)) == 1.0


def test_site_keys():
    assert site_key('HMP Winchester') == 'hmpwinchester'
    assert site_key('HMP/YOI Forest Bank') == 'hmpyoiforestbank'
    assert site_key('&D') == '' and site_key(None) == ''                # misread: unknown
    assert same_site('hmpwinchester', 'hmpwinchestcr')                  # one misread letter
    assert not same_site('hmpwinchester', 'hmpyoiforestbank')
    # A site line that could name a person is only ever stored as a hash.
    assert site_key('Mr John Smith Healthcare').startswith('sha:')
    assert site_name('Mr John Smith Healthcare') is None
    assert site_name('HMP Winchester') == 'HMP Winchester'


def test_same_layout_is_one_template_per_site():
    eng = engine()
    _, a = run(eng, prescription(site='HMP Winchester'), 'job-001')
    _, b = run(eng, prescription(site='HMP Winchester', name='Ms Jane Doe', prisoner='B7654CD'), 'job-002')
    _, c = run(eng, prescription(site='HMP Winchestcr'), 'job-003')    # site line misread
    _, d = run(eng, prescription(site='HMP Forest Bank'), 'job-004')
    assert a['template_id'] == b['template_id'] == c['template_id']
    assert b['match_route'] in ('exact', 'strong')
    assert d['template_id'] != a['template_id'] and d['new_template'] is True
    assert a['template_site'] == 'HMP Winchester' and d['template_site'] == 'HMP Forest Bank'
    templates = {t['template_id']: t for t in eng.usable_templates()}
    assert templates[a['template_id']]['site_key'] == 'hmpwinchester'
    assert templates[d['template_id']]['site_key'] == 'hmpforestbank'
