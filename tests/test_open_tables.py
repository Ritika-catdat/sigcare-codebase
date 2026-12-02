"""In-possession and not-in-possession tables are read whatever column headings they print."""
from prescription_ocr.config import Config
from prescription_ocr.coordinates import with_coordinates
from prescription_ocr.document_parser import Document
from prescription_ocr.output_contract import build_output
from prescription_ocr.prescription_extractor import extract
from template_fixtures import Form

SOURCE = {'prescription_id': 'job-001', 'bucket': 'b', 'key': 'p.pdf', 'prescription_number': 1}


def page(*tables):
    """tables: (heading or None, headers, rows, top)."""
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Patient Name: Mr John Smith', .08, .10)
    f.line('Date of Birth: 19 Dec 1990', .08, .13)
    f.line('Prisoner Number: A1234BC', .08, .16)
    for heading, headers, rows, top in tables:
        if heading:
            f.line(heading, .08, top - .03)
        rest = (.84 - .30) / (len(headers) - 1)
        f.table(headers, rows, .08, top, widths=[.30] + [rest] * (len(headers) - 1))
    return f.response()


def deliver(response):
    internal = extract(response, SOURCE, Config())
    doc = Document(response)
    plain = build_output(internal, doc, internal['extraction_metadata']['handwriting'], SOURCE, 'b', 'k')
    return plain, with_coordinates(plain, internal, doc)


IP_HEADERS = ['Drug Name', 'Dose', 'Start Date', 'Days Duration', 'Quantity']
IP_ROW = ['Paracetamol 500mg tablets', '1 tablet', '01 Nov 2026', '28', '28 tablet']


def test_unknown_column_is_delivered_under_its_heading():
    before, _ = deliver(page(('In Possession Medication', IP_HEADERS, [IP_ROW], .25)))
    plain, out = deliver(page(('In Possession Medication', IP_HEADERS + ['Route'], [IP_ROW + ['Oral']], .25)))
    record = plain['in_possession'][0]
    assert record['other_columns'] == [{'column_header': 'Route', 'value': 'Oral'}]
    # Every known field is exactly as before.
    assert {k: v for k, v in record.items() if k != 'other_columns'} == \
           {k: v for k, v in before['in_possession'][0].items() if k != 'other_columns'}
    assert before['in_possession'][0]['other_columns'] == []
    [column] = out['in_possession'][0]['other_columns']
    assert column['column_header'] == 'Route' and column['value']['value'] == 'Oral'
    assert len(column['value']['coordinates'][0]['points']) == 4


def test_short_tables_are_read_under_their_heading():
    plain, _ = deliver(page(
        ('IN Possession Prescriptions', ['Drug name', 'Script Notes'],
         [['Colecalciferol 800unit capsules', '1 capsule, 1 times a day']], .25),
        ('NOT in Possession Prescriptions', ['Drug name', 'Directions'],
         [['Sertraline 50mg tablets', 'One each morning']], .45)))
    [ip] = plain['in_possession']
    assert ip['drug_name'] == 'Colecalciferol 800unit capsules'
    assert ip['script_notes'] == '1 capsule, 1 times a day'
    [nip] = plain['not_in_possession']
    assert nip['drug_name'] == 'Sertraline 50mg tablets'
    assert nip['other_columns'] == [{'column_header': 'Directions', 'value': 'One each morning'}]


def test_short_table_without_a_possession_heading_is_unchanged():
    plain, _ = deliver(page(('Variable Dose Medication', ['Drug name', 'Script Notes'],
                             [['Colecalciferol 800unit capsules', '1 capsule']], .25)))
    assert plain['in_possession'] == [] and plain['not_in_possession'] == []


MOORLAND_HEADERS = ['Drug name', 'Script Notes', '', 'Administration dose', 'Start date', 'End date', 'Quantity']
MOORLAND_ROW = ['Colecalciferol caps', '1 capsule daily', 's per 1', '1 cap 08:00', '16 Oct 2026', '13 Nov 2026',
                '28 capsule']


def moorland(heading):
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Patient Name: Mr John Smith', .08, .10)
    f.line('Date of Birth: 19 Dec 1990', .08, .13)
    f.line('Prisoner Number: A1234BC', .08, .16)
    f.line(heading, .05, .21)
    f.table(MOORLAND_HEADERS, [MOORLAND_ROW], .05, .24,
            widths=[.17, .13, .07, .17, .11, .11, .10])
    return f.response()


def test_in_possession_heading_wins_over_not_in_possession_columns():
    # A form whose in-possession table also prints an administration column and an end
    # date: the columns alone score it as not in possession; its heading says otherwise.
    plain, _ = deliver(moorland('IN Possession Prescriptions'))
    assert plain['not_in_possession'] == []
    [record] = plain['in_possession']
    assert record['drug_name'] == 'Colecalciferol caps'
    assert record['script_notes'] == '1 capsule daily' and record['start_date'] == '16 Oct 2026'
    assert record['other_columns'] == [
        {'column_header': 'Administration dose', 'value': '1 cap 08:00'},
        {'column_header': 'End date', 'value': '13 Nov 2026'}]          # no heading-less "s per 1" column


def test_same_table_under_another_heading_stays_not_in_possession():
    plain, _ = deliver(moorland('Variable Dose Medication'))
    assert plain['in_possession'] == []
    [record] = plain['not_in_possession']
    assert record['administration_dose_time_description'] == '1 cap 08:00'
