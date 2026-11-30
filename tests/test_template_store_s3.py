"""Template store in S3 (simulated with moto): encryption, SSE-KMS, conflicts, KMS data key, retention."""
import copy
import time

import boto3
import pytest
from moto import mock_aws

from prescription_ocr.templates.config import TemplateConfig
from prescription_ocr.templates.crypto import Cipher, cipher_from_env
from prescription_ocr.templates.feedback import FeedbackService, Relearner
from prescription_ocr.templates.store import EncryptedStore, S3Backend, Update, make_store
from template_fixtures import prescription
from test_template_store import KEY, PATIENT_VALUES, FakeKMS
from test_templates_feedback import UNKNOWN, engine, feedback, run

BUCKET = 'sigcare-test-bucket'
URI = f's3://{BUCKET}/templates/'


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client('s3', region_name='eu-west-2')
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={'LocationConstraint': 'eu-west-2'})
        yield client


def s3_store(client, key=KEY):
    return EncryptedStore(S3Backend(URI, client=client), Cipher(key))


def objects(client):
    return [o['Key'] for o in client.list_objects_v2(Bucket=BUCKET).get('Contents', [])]


def test_everything_is_kept_in_the_s3_location_encrypted(s3):
    eng = engine(store=s3_store(s3))
    response = prescription(**UNKNOWN)
    out, meta = run(eng, response)
    fixed = copy.deepcopy(out)
    fixed['prisoner_number'] = 'A1234BC'
    FeedbackService(eng).submit(feedback('fb-1', record=fixed))
    assert Relearner(eng, lambda loc: response).retrain_windows()[0]['status'] == 'retrained'
    keys = objects(s3)
    assert keys and all(k.startswith('templates/') for k in keys)
    assert 'templates/templates.json.enc' in keys
    assert {k.split('/')[1] for k in keys} >= {'templates.json.enc', 'ledger', 'feedback-index', 'feedback',
                                               'evidence'}
    dated = [k for k in keys if k.split('/')[1] == 'feedback']
    assert len(dated) == 1 and dated[0].split('/')[-1].startswith('job-001-')
    for key in keys:
        body = s3.get_object(Bucket=BUCKET, Key=key)['Body'].read()
        assert body[:4] == b'SGT1'
        assert not any(v in body for v in PATIENT_VALUES), key
        assert s3.head_object(Bucket=BUCKET, Key=key)['ServerSideEncryption'] == 'aws:kms'
        for ident in ('fb-1', meta['template_id']):
            assert ident not in key
        if key not in dated:                      # only dated feedback files carry the extraction id
            assert 'job-001' not in key
    # a fresh store instance (e.g. the other container) reads the same templates
    again = s3_store(s3)
    assert again.get(f"TEMPLATE#{meta['template_id']}", 'V#0001')['status'] == 'superseded'
    assert again.get(f"TEMPLATE#{meta['template_id']}", 'V#0002')['status'] == 'provisional'
    assert again.get(f"WINDOW#{meta['template_id']}", 'WINDOW')['feedback'] == 1


def test_api_and_worker_never_overwrite_each_other(s3):
    api, worker = s3_store(s3), s3_store(s3)
    api.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'reviewed_docs': 0})
    worker.get('TEMPLATE#t', 'V#0001')                    # worker caches the current version
    for _ in range(3):
        api.update(Update('TEMPLATE#t', 'V#0001', add={'reviewed_docs': 1}))
    # the worker's next write is based on a stale copy: S3 rejects it and it is re-applied
    worker.update(Update('TEMPLATE#t', 'V#0001', add={'reviewed_docs': 10}))
    assert api.get('TEMPLATE#t', 'V#0001')['reviewed_docs'] == 13


def test_conflicting_write_is_retried_on_the_latest_version(s3, monkeypatch):
    a, b = s3_store(s3), s3_store(s3)
    a.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'n': 0})
    real_write = a.backend.write
    interfered = []

    def write(name, data, **kw):
        if name == 'templates.json.enc' and not interfered:
            interfered.append(1)
            b.update(Update('TEMPLATE#t', 'V#0001', add={'n': 100}))   # someone else writes in between
        return real_write(name, data, **kw)
    monkeypatch.setattr(a.backend, 'write', write)
    a.update(Update('TEMPLATE#t', 'V#0001', add={'n': 1}))
    assert b.get('TEMPLATE#t', 'V#0001')['n'] == 101


def test_kms_data_key_lives_in_s3_and_is_created_once(s3, monkeypatch):
    monkeypatch.delenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', raising=False)
    monkeypatch.setenv('SIGCARE_TEMPLATE_KMS_KEY_ID', 'alias/sigcare-templates')
    kms = FakeKMS()
    backend = S3Backend(URI, client=s3)
    first = EncryptedStore(backend, cipher_from_env(backend, kms_client=kms))
    first.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'status': 'active'})
    second_backend = S3Backend(URI, client=s3)
    second = EncryptedStore(second_backend, cipher_from_env(second_backend, kms_client=kms))
    assert second.get('TEMPLATE#t', 'V#0001')['status'] == 'active'
    assert kms.generated == 1 and 'templates/datakey.kms' in objects(s3)


def test_retention_purge_deletes_s3_objects(s3):
    eng = engine(store=s3_store(s3))
    out, _ = run(eng, prescription(), 'job-001')
    run(eng, prescription(name='Ms Jane Doe'), 'job-002')
    eng.store.update(Update('EXTRACTION#job-002', 'SNAPSHOT', set={'ttl': int(time.time()) - 10}))
    eng.store.update(Update('LOCATION#s3://b/split/job-002.pdf', 'INDEX', set={'ttl': int(time.time()) - 10}))
    ledger = lambda: [k for k in objects(s3) if k.startswith('templates/ledger/')]      # noqa: E731
    before = len(ledger())
    assert eng.housekeeping()['purged']['ledger'] == 1
    assert len(ledger()) == before - 2
    assert eng.store.get('EXTRACTION#job-001', 'SNAPSHOT') is not None


def test_make_store_uses_the_configured_s3_location(s3, monkeypatch):
    monkeypatch.setenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', 'MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=')
    monkeypatch.delenv('SIGCARE_TEMPLATE_KMS_KEY_ID', raising=False)
    store = make_store(TemplateConfig(enabled=True, store='s3', s3_uri=URI, region='eu-west-2'))
    store.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'status': 'active'})
    assert objects(s3) == ['templates/templates.json.enc']
    with pytest.raises(ValueError):
        make_store(TemplateConfig(enabled=True, store='s3', s3_uri=''))
    with pytest.raises(Exception):                         # wrong key: refuses at start-up
        monkeypatch.setenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', 'eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg=')
        make_store(TemplateConfig(enabled=True, store='s3', s3_uri=URI, region='eu-west-2'))


# --------------------------------------------------------------------------- separate feedback folder
FEEDBACK_URI = f's3://{BUCKET}/feedback/'


def split_store(client, key=KEY):
    return EncryptedStore(S3Backend(URI, client=client, feedback_uri=FEEDBACK_URI), Cipher(key))


def test_feedback_files_can_live_in_their_own_top_level_folder(s3):
    eng = engine(store=split_store(s3))
    response = prescription(**UNKNOWN)
    out, meta = run(eng, response)
    fixed = copy.deepcopy(out)
    fixed['prisoner_number'] = 'A1234BC'
    FeedbackService(eng).submit(feedback('fb-1', record=fixed))
    assert Relearner(eng, lambda loc: response).retrain_windows()[0]['status'] == 'retrained'

    keys = objects(s3)
    dated = [k for k in keys if k.startswith('feedback/')]
    # feedback/<yyyy>/<MMM>/<dd>/<extraction id>-<id>.json.enc, beside templates/
    assert len(dated) == 1 and len(dated[0].split('/')) == 5 and dated[0].split('/')[-1].startswith('job-001-')
    assert not any(k.startswith('templates/feedback/') for k in keys)
    assert {k.split('/')[0] for k in keys} == {'templates', 'feedback'}
    assert 'templates/templates.json.enc' in keys and any(k.startswith('templates/feedback-index/') for k in keys)
    body = s3.get_object(Bucket=BUCKET, Key=dated[0])['Body'].read()
    assert body[:4] == b'SGT1' and not any(v in body for v in PATIENT_VALUES)
    assert s3.head_object(Bucket=BUCKET, Key=dated[0])['ServerSideEncryption'] == 'aws:kms'

    # Another container sees and reads the same file through the store's names.
    again = split_store(s3)
    names = again.list_documents()
    assert names == ['feedback/' + dated[0][len('feedback/'):]]
    assert again.get_document(names[0])['approved_output']['prisoner_number'] == 'A1234BC'
    day = '/'.join(names[0].split('/')[:4]) + '/'
    assert again.list_documents(day) == names
    again.delete_document(names[0])
    assert not [k for k in objects(s3) if k.startswith('feedback/')]


def test_feedback_location_must_be_a_folder_apart_from_the_templates(s3):
    with pytest.raises(ValueError):
        S3Backend(URI, client=s3, feedback_uri=f's3://{BUCKET}/')               # bucket root: among day folders
    with pytest.raises(ValueError):
        S3Backend(URI, client=s3, feedback_uri=f's3://{BUCKET}/templates/fb/')  # inside the template prefix
    with pytest.raises(ValueError):
        S3Backend(URI, client=s3, feedback_uri='feedback/')


def test_make_store_reads_the_feedback_location_from_config(s3, monkeypatch):
    monkeypatch.setenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', 'MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=')
    monkeypatch.delenv('SIGCARE_TEMPLATE_KMS_KEY_ID', raising=False)
    monkeypatch.setenv('SIGCARE_TEMPLATE_S3_URI', URI)
    monkeypatch.setenv('SIGCARE_FEEDBACK_S3_URI', FEEDBACK_URI)
    cfg = TemplateConfig.from_env()
    assert cfg.feedback_s3_uri == FEEDBACK_URI
    store = make_store(TemplateConfig(enabled=True, store='s3', s3_uri=URI, feedback_s3_uri=FEEDBACK_URI,
                                      region='eu-west-2'))
    store.put_document('feedback/2026/Nov/30/job-9-001-x.json.enc', {'a': 1})
    assert 'feedback/2026/Nov/30/job-9-001-x.json.enc' in objects(s3)
    assert store.get_document('feedback/2026/Nov/30/job-9-001-x.json.enc') == {'a': 1}
