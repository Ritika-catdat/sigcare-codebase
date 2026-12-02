"""Every extracted value is delivered as {"value", "coordinates"}: 4 corner points per page."""
import copy

from prescription_ocr.coordinates import located, regions, strip_coordinates, with_coordinates
from prescription_ocr.document_parser import Document
from prescription_ocr.output_contract import build_output, failed_output
from prescription_ocr.prescription_extractor import extract
from template_fixtures import Form, prescription
from test_templates_feedback import UNKNOWN, engine, feedback, run

SOURCE = {'prescription_id': 'job-001', 'bucket': 'b', 'key': 'p.pdf', 'prescription_number': 1,
          'prescription_location': 's3://b/split/p.pdf'}


def delivered(response):
    internal = extract(response, SOURCE)
    doc = Document(response)
    plain = build_output(internal, doc, internal['extraction_metadata']['handwriting'], SOURCE, 'b', 'k')
    return plain, with_coordinates(plain, internal, doc)


def box(coords):
    xs = [p['x'] for p in coords[0]['points']]
    ys = [p['y'] for p in coords[0]['points']]
    return min(xs), min(ys), max(xs), max(ys)


def test_every_extracted_value_has_four_corner_points():
    plain, out = delivered(prescription())
    for name in ('site_name', 'patient_name', 'first_name', 'last_name', 'date_of_birth', 'prisoner_number',
                 'address', 'postcode'):
        assert out[name]['value'] == plain[name], name
        coords = out[name]['coordinates']
        assert len(coords) == 1 and coords[0]['page'] == 1, name
        assert len(coords[0]['points']) == 4, name
        assert all(0 <= p['x'] <= 1 and 0 <= p['y'] <= 1 for p in coords[0]['points'])
    record, plain_record = out['in_possession'][0], plain['in_possession'][0]
    for name in ('drug_name', 'dose', 'start_date', 'days_duration', 'quantity'):
        assert record[name]['value'] == plain_record[name] and len(record[name]['coordinates'][0]['points']) == 4
    # Not read from the page: unchanged plain values.
    for name in ('overall_ocr_confidence', 'identification_ocr_confidence', 'flag_for_review',
                 'file_name', 'prescription_number', 'prescription_location', 'in_possession_record_count'):
        assert out[name] == plain[name]
    assert record['record_ocr_confidence'] == plain_record['record_ocr_confidence']


def test_the_box_covers_the_value_not_its_label():
    _, out = delivered(prescription())
    # "Patient Name: Mr John Smith" starts at x=0.08: the value starts after the label.
    left, top, right, bottom = box(out['patient_name']['coordinates'])
    assert left > .15 and abs(top - .10) < .01
    first = box(out['first_name']['coordinates'])
    last = box(out['last_name']['coordinates'])
    assert left <= first[0] < first[2] < last[0] < last[2] <= right + 1e-9        # John, then Smith
    # A transformed value takes the position of the value it comes from.
    assert out['date_of_birth_transformed']['coordinates'] == out['date_of_birth']['coordinates']
    assert out['date_of_birth_transformed']['value'] == '1990-12-19'


def test_empty_values_have_no_coordinates():
    _, out = delivered(prescription())
    assert out['middle_name'] == {'value': '', 'coordinates': []}
    assert out['in_possession'][0]['script_notes'] == {'value': '', 'coordinates': []}


def test_a_value_continued_on_the_next_page_has_one_box_per_page():
    words = [{'page': 1, 'box': {'Left': .1, 'Top': .9, 'Width': .2, 'Height': .02}, 'polygon': [], 'text': 'a'},
             {'page': 2, 'box': {'Left': .1, 'Top': .05, 'Width': .3, 'Height': .02}, 'polygon': [], 'text': 'b'}]
    out = regions(words)
    assert [r['page'] for r in out] == [1, 2]
    assert out[1]['points'] == [{'x': .1, 'y': .05}, {'x': .4, 'y': .05}, {'x': .4, 'y': .07}, {'x': .1, 'y': .07}]


def test_one_line_follows_a_slightly_rotated_scan():
    tilt = .01
    words = [{'page': 1, 'box': {'Left': .1, 'Top': .5, 'Width': .1, 'Height': .02}, 'text': 'Mr',
              'polygon': [{'X': .1, 'Y': .5}, {'X': .2, 'Y': .5 + tilt}, {'X': .2, 'Y': .52 + tilt}, {'X': .1, 'Y': .52}]},
             {'page': 1, 'box': {'Left': .21, 'Top': .51, 'Width': .1, 'Height': .02}, 'text': 'Smith',
              'polygon': [{'X': .21, 'Y': .51}, {'X': .31, 'Y': .52}, {'X': .31, 'Y': .54}, {'X': .21, 'Y': .53}]}]
    points = regions(words)[0]['points']
    assert points == [{'x': .1, 'y': .5}, {'x': .31, 'y': .52}, {'x': .31, 'y': .54}, {'x': .1, 'y': .52}]


def test_handwritten_notes_are_located():
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Example Road, Exampletown, EX1 2AB', .30, .055)
    f.line('Patient Name: Mr John Smith', .08, .10)
    f.line('Prisoner Number: A1234BC', .08, .13)
    f.line('Please review dose on Monday', .08, .80, text_type='HANDWRITING')
    plain, out = delivered(f.response())
    assert plain['hand_written_notes'][0]['note'] == 'Please review dose on Monday'
    note = out['hand_written_notes'][0]
    assert note['note']['value'] == 'Please review dose on Monday'
    assert note['note']['coordinates'][0]['page'] == 1
    assert abs(box(note['note']['coordinates'])[1] - .80) < .01
    assert note['note_ocr_confidence'] == plain['hand_written_notes'][0]['note_ocr_confidence']


def test_failed_extraction_keeps_the_same_shape():
    out = with_coordinates(failed_output(SOURCE, ['Textract failed']))
    assert out['patient_name'] == {'value': '', 'coordinates': []}
    assert out['in_possession'] == []
    assert out['review_reason'] == [{'value': 'Textract failed', 'coordinates': []}]


def test_strip_coordinates_gives_back_the_plain_contract():
    plain, out = delivered(prescription())
    assert strip_coordinates(out) == plain
    # A value sent back without its coordinates is accepted too.
    assert strip_coordinates({'patient_name': {'value': 'Mr A'}}) == {'patient_name': 'Mr A'}
    assert strip_coordinates(located('x', [])) == 'x'


def test_feedback_accepts_the_delivered_shape():
    from prescription_ocr.templates.feedback import FeedbackService
    eng = engine()
    plain, _ = run(eng, prescription(**UNKNOWN))
    response = prescription(**UNKNOWN)
    internal = extract(response, {**SOURCE, 'prescription_id': 'job-001',
                                  'prescription_location': 's3://b/split/job-001.pdf', 'key': 'job-001.pdf'})
    wrapped = with_coordinates(plain, internal, Document(response))
    approved = copy.deepcopy(wrapped)
    approved['prisoner_number']['value'] = 'A1234BC'            # the reviewer's correction
    result = FeedbackService(eng).submit(feedback('fb-1', record=approved))
    assert result['status'] == 'accepted'
    # Only the corrected value counts; coordinates are never differences.
    assert result['change_counts'] == {'mapping': 1, 'ocr': 0, 'handwriting': 0, 'other': 0}


# --------------------------------------------------------------------------- review reasons
from prescription_ocr.coordinates import reason_coordinates  # noqa: E402


def _context(f):
    """A page with one in-possession row whose notes say "Take with food" (row 2 of its table)."""
    f.title('HMP Example Healthcare', .30, .03)
    notes = f.line('Take with food', .60, .50)
    drug = f.line('Sertraline 50mg tablets', .08, .50)
    doc = Document(f.response())
    row = {'drug_name': 'Sertraline 50mg tablets', 'medication_notes': 'Take with food', 'dose': '',
           '_provenance': {'drug_name': doc.provenance([drug]), 'medication_notes': doc.provenance([notes])},
           '_source': {'page': 1, 'row': 2}}
    return {'doc': doc, 'internal': {'in_possession_medicines': [row]}, 'out': {}}


def test_every_review_reason_is_delivered_with_coordinates():
    plain, out = delivered(prescription())
    assert [r['value'] for r in out['review_reason']] == plain['review_reason']
    assert all(set(r) == {'value', 'coordinates'} for r in out['review_reason'])


def test_record_reasons_point_at_the_field_or_the_row():
    ctx = _context(Form())
    notes = reason_coordinates('in_possession record 1: medication notes present', ctx)
    assert len(notes) == 1 and box(notes)[0] >= .59 and abs(box(notes)[1] - .50) < .01
    row = reason_coordinates('in_possession record 1: OCR confidence below 0.9: 0.8500', ctx)
    assert box(row)[0] < .09 and box(row)[2] > .6                     # drug name to notes
    named = reason_coordinates('in_possession_medicines page 1 row 2: Low OCR confidence: medication_notes', ctx)
    assert named == notes
    missing = reason_coordinates('in_possession_medicines page 1 row 2: Missing critical fields: dose', ctx)
    assert missing == row                                             # nothing to box but the row
    assert reason_coordinates('in_possession record 9: medication notes present', ctx) == []
    assert reason_coordinates('in_possession_medicines page 1 row 7: Missing critical fields: dose', ctx) == []


def test_reasons_about_the_whole_prescription_have_none():
    ctx = _context(Form())
    for reason in ('Missing required patient field: prisoner_number', 'Provider not identified',
                   'New template: outputs are reviewed for 7 days or 20 feedbacks',
                   "Textract warnings: [{'ErrorCode': 'X'}]", 'Neither in_possession nor not_in_possession contains a record'):
        assert reason_coordinates(reason, ctx) == []


def test_identification_and_handwriting_reasons():
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Example Road, Exampletown, EX1 2AB', .30, .055)
    f.line('Patient Name: Mr John Smith', .08, .10)
    f.line('Date of Birth: 19 Dec 1990', .08, .13)
    f.line('Prisoner Number: A1234BC', .08, .16)
    f.line('Please review dose on Monday', .08, .80, text_type='HANDWRITING')
    _, out = delivered(f.response())
    ctx = {'doc': Document(f.response()), 'internal': {'patient': {}}, 'out': out}
    ident = reason_coordinates('Identification OCR confidence below 0.9: 0.8000', ctx)
    assert [round(box([c])[1], 2) for c in ident] == [.10, .13, .16]
    hand = reason_coordinates('Handwritten notes present', ctx)
    assert hand == out['hand_written_notes'][0]['note']['coordinates']
    delivered_reason = next(r for r in out['review_reason'] if r['value'] == 'Handwritten notes present')
    assert delivered_reason['coordinates'] == hand


def test_overall_confidence_points_at_the_poorly_read_lines():
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Paracetamol 500mg tablets', .08, .40)
    f.line('Sertra1ine 5Omg', .08, .60, conf=55.0)
    ctx = {'doc': Document(f.response()), 'internal': {'patient': {}}, 'out': {}}
    low = reason_coordinates('Overall OCR confidence below 0.9: 0.8500', ctx)
    assert len(low) == 1 and abs(box(low)[1] - .60) < .01


def _scanned_sideways(response):
    """The same page scanned turned 90 degrees: text runs down the image."""
    response = copy.deepcopy(response)
    for block in response['Blocks']:
        geometry = block.get('Geometry')
        if not geometry:
            continue
        points = [{'X': 1 - p['Y'], 'Y': p['X']} for p in geometry.get('Polygon') or []]
        if points:
            geometry['Polygon'] = points
            xs, ys = [p['X'] for p in points], [p['Y'] for p in points]
            geometry['BoundingBox'] = {'Left': min(xs), 'Top': min(ys),
                                       'Width': max(xs) - min(xs), 'Height': max(ys) - min(ys)}
        else:
            b = geometry['BoundingBox']
            geometry['BoundingBox'] = {'Left': 1 - b['Top'] - b['Height'], 'Top': b['Left'],
                                       'Width': b['Height'], 'Height': b['Width']}
    return response


def test_page_scanned_sideways_has_coordinates_on_the_upright_page():
    # A page stored sideways is shown the right way up: the boxes must land on the
    # value as read, not where it sits in the sideways image.
    upright_plain, upright = delivered(prescription())
    plain, out = delivered(_scanned_sideways(prescription()))
    assert plain['patient_name'] == upright_plain['patient_name']
    for name in ('patient_name', 'date_of_birth', 'prisoner_number'):
        for a, b in zip(box(out[name]['coordinates']), box(upright[name]['coordinates'])):
            assert abs(a - b) < 1e-3, name
    drug, upright_drug = out['in_possession'][0]['drug_name'], upright['in_possession'][0]['drug_name']
    for a, b in zip(box(drug['coordinates']), box(upright_drug['coordinates'])):
        assert abs(a - b) < 1e-3
    # Corners still run top-left, top-right, bottom-right, bottom-left on the upright page.
    tl, tr, br, bl = out['patient_name']['coordinates'][0]['points']
    assert tl['x'] < tr['x'] and tl['y'] < bl['y'] and abs(tr['y'] - tl['y']) < 1e-3
