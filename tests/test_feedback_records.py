"""Stored feedback: one file per approved record in the day's feedback folder, with the
prescription number, file name and extraction date, the OCR output and the approved output."""
import copy
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from prescription_ocr.templates import lifecycle as lc
from prescription_ocr.templates.feedback import (FeedbackService, FeedbackValidationError, feedback_day_folder,
                                                 feedback_documents)
from prescription_ocr.templates.store import Update
from template_fixtures import prescription
from test_templates_feedback import UNKNOWN, engine, feedback, run


def stored(eng):
    return feedback_documents(eng.store)


def test_each_approved_record_is_stored_with_number_file_name_and_extraction_date():
    eng = engine()
    out, meta = run(eng, prescription(**UNKNOWN), 'job-007')
    approved = copy.deepcopy(out)
    approved['prisoner_number'] = 'A1234BC'
    result = FeedbackService(eng).submit(feedback('fb-1', 'job-007', approved))
    ledger = eng.get_extraction('job-007')
    assert result['prescription_number'] == '7' and result['file_name'] == 'job-007.pdf'
    assert result['extraction_date'] == ledger['extracted_at']

    [doc] = stored(eng)
    today = feedback_day_folder(lc.now_utc())
    assert doc['_document'] == result['stored_as'] and doc['_document'].startswith(today)
    assert doc['_document'].split('/')[-1].startswith('job-007-')
    assert doc['schema'] == 'sigcare.feedback.v1'
    assert (doc['prescription_number'], doc['file_name'], doc['extraction_date']) == \
        ('7', 'job-007.pdf', ledger['extracted_at'])
    assert doc['ocr_output'] == out                                 # what SigCare sent
    assert doc['approved_output']['prisoner_number'] == 'A1234BC'   # what the user approved
    assert doc['differences'][0]['field'] == 'prisoner_number'
    assert doc['template']['template_id'] == meta['template_id'] and doc['outcome'] == result['outcome']
    assert doc['prescription_location'] == 's3://b/split/job-007.pdf'


def test_index_entry_holds_no_patient_data():
    eng = engine()
    out, _ = run(eng, prescription(), 'job-001')
    FeedbackService(eng).submit(feedback('fb-1', record=copy.deepcopy(out)))
    index = eng.store.get('FEEDBACK#fb-1', 'FEEDBACK')
    text = json.dumps(index)
    for value in ('John Smith', 'A1234BC', '19 Dec 1990', 'Paracetamol'):
        assert value not in text
    assert index['document'] and index['prescription_number'] == '1' and index['file_name'] == 'job-001.pdf'


@pytest.mark.parametrize('when, folder', [
    (datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc), 'feedback/2026/Nov/27/'),
    (datetime(2026, 11, 30, 23, 30, tzinfo=timezone.utc), 'feedback/2026/Nov/30/'),   # GMT: still the 30th
    (datetime(2026, 6, 30, 23, 30, tzinfo=timezone.utc), 'feedback/2026/Jul/01/'),    # BST: already 1 July
])
def test_day_folder_follows_london_time(when, folder):
    assert feedback_day_folder(when) == folder


def test_day_folder_uses_the_s3_month_case(monkeypatch):
    when = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setenv('SIGCARE_S3_MONTH_CASE', 'upper')
    assert feedback_day_folder(when) == 'feedback/2026/NOV/27/'
    monkeypatch.setenv('SIGCARE_S3_MONTH_CASE', 'lower')
    assert feedback_day_folder(when) == 'feedback/2026/nov/27/'


def test_missing_number_and_file_name_are_filled_from_what_was_sent():
    eng = engine()
    out, _ = run(eng, prescription(), 'job-003')
    approved = {k: v for k, v in out.items() if k not in ('prescription_number', 'file_name')}
    result = FeedbackService(eng).submit(feedback('fb-1', 'job-003', approved))
    assert result['status'] == 'accepted'
    [doc] = stored(eng)
    assert doc['prescription_number'] == '3' and doc['file_name'] == 'job-003.pdf'


@pytest.mark.parametrize('field, value', [('prescription_number', '9'), ('file_name', 'other.pdf')])
def test_record_that_contradicts_its_prescription_is_rejected(field, value):
    eng = engine()
    out, _ = run(eng, prescription(), 'job-002')
    approved = {**copy.deepcopy(out), field: value}
    with pytest.raises(FeedbackValidationError) as err:
        FeedbackService(eng).submit(feedback('fb-1', 'job-002', approved))
    assert field in str(err.value) and 'does not match' in str(err.value)
    assert stored(eng) == [] and eng.store.get('FEEDBACK#fb-1', 'FEEDBACK') is None


def test_prescription_without_a_number_is_rejected():
    eng = engine()
    out, _ = run(eng, prescription(), 'job-001')
    ledger = eng.get_extraction('job-001')
    ledger['output']['prescription_number'] = ''
    eng.store.update(Update('EXTRACTION#job-001', 'SNAPSHOT',
                            set={'output_json': json.dumps(ledger['output'])}))
    approved = {k: v for k, v in out.items() if k != 'prescription_number'}
    with pytest.raises(FeedbackValidationError) as err:
        FeedbackService(eng).submit(feedback('fb-1', record=approved))
    assert 'prescription_number is missing' in str(err.value)


def test_job_result_stores_one_file_per_prescription_with_its_own_number():
    eng = engine()
    results = []
    for n in (1, 2):
        out, _ = run(eng, prescription(name=f'Mr Person {n}'), f'jobx-{n:03d}')
        results.append({'prescription_number': n, 'extraction_id': f'jobx-{n:03d}', 'prescription': out})
    from prescription_ocr.templates.feedback import split_payload
    service = FeedbackService(eng)
    answers = [service.submit(item) for item in split_payload({'job_id': 'jobx', 'results': results})]
    assert [a['prescription_number'] for a in answers] == ['1', '2']
    docs = stored(eng)
    assert sorted(d['prescription_number'] for d in docs) == ['1', '2']
    assert sorted(d['file_name'] for d in docs) == ['jobx-001.pdf', 'jobx-002.pdf']


def test_duplicate_reports_where_the_record_is():
    eng = engine()
    out, _ = run(eng, prescription(), 'job-001')
    first = FeedbackService(eng).submit(feedback('fb-1', record=copy.deepcopy(out)))
    again = FeedbackService(eng).submit(feedback('fb-1', record=copy.deepcopy(out)))
    assert again['status'] == 'duplicate' and again['stored_as'] == first['stored_as']
    assert again['prescription_number'] == '1' and len(stored(eng)) == 1


def test_export_one_day_and_one_month():
    eng = engine()
    out, _ = run(eng, prescription(), 'job-001')
    FeedbackService(eng).submit(feedback('fb-1', record=copy.deepcopy(out)))
    today = lc.now_utc().astimezone(__import__('zoneinfo').ZoneInfo('Europe/London'))
    service = FeedbackService(eng)
    assert len(service.export(day=today.strftime('%Y-%m-%d'))) == 1
    assert len(service.export(month=today.strftime('%Y-%m'))) == 1
    assert service.export(day=(today - timedelta(days=1)).strftime('%Y-%m-%d')) == []


def test_retention_deletes_the_file_with_its_index_and_old_day_folders():
    eng = engine()
    out, _ = run(eng, prescription(), 'job-001')
    FeedbackService(eng).submit(feedback('fb-1', record=copy.deepcopy(out)))
    eng.store.put_document('feedback/2024/Jan/05/job-999-orphan.json.enc', {'feedback_id': 'old'})
    eng.store.update(Update('FEEDBACK#fb-1', 'FEEDBACK',
                            set={'received_at': lc.iso(lc.now_utc() - timedelta(days=400))}))
    removed = eng.store.purge(time.time(), 365)
    assert removed['feedback'] == 2
    assert stored(eng) == [] and eng.store.get('FEEDBACK#fb-1', 'FEEDBACK') is None


def test_learning_reads_the_stored_files():
    from prescription_ocr.templates.learning import examples_from_feedback
    eng = engine()
    out, meta = run(eng, prescription(drugs=(('Sertra1ine 50mg tablets', '1 daily'),)), 'job-001')
    approved = copy.deepcopy(out)
    approved['in_possession'][0]['drug_name'] = 'Sertraline 50mg tablets'
    FeedbackService(eng).submit(feedback('fb-1', record=approved))
    [example] = examples_from_feedback(stored(eng))
    assert example['template_id'] == meta['template_id']
    assert example['sent']['in_possession'][0]['drug_name'] == 'Sertra1ine 50mg tablets'
    assert example['approved']['in_possession'][0]['drug_name'] == 'Sertraline 50mg tablets'


def test_s3_layout_has_dated_feedback_folder(tmp_path):
    import boto3
    from moto import mock_aws

    from prescription_ocr.templates.crypto import Cipher
    from prescription_ocr.templates.store import EncryptedStore, S3Backend
    with mock_aws():
        s3 = boto3.client('s3', region_name='eu-west-2')
        s3.create_bucket(Bucket='sigcare-templates-test', CreateBucketConfiguration={'LocationConstraint': 'eu-west-2'})
        store = EncryptedStore(S3Backend('s3://sigcare-templates-test/templates/', client=s3), Cipher(b'k' * 32))
        eng = engine(store=store)
        out, _ = run(eng, prescription(), 'job-004')
        result = FeedbackService(eng).submit(feedback('fb-1', 'job-004', copy.deepcopy(out)))
        keys = [o['Key'] for o in s3.list_objects_v2(Bucket='sigcare-templates-test')['Contents']]
        assert f"templates/{result['stored_as']}" in keys
        assert result['stored_as'].startswith(feedback_day_folder(lc.now_utc()))
        assert len(FeedbackService(eng).export()) == 1
