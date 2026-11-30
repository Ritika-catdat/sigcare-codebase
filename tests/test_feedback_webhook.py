"""Feedback webhook (FastAPI), CLI and worker housekeeping."""
import copy
import time
import uuid

import jwt
import pytest
from fastapi.testclient import TestClient

from prescription_ocr.templates import reset_engine
from template_fixtures import prescription
from test_templates_feedback import UNKNOWN, engine, feedback, run

SECRET = 'a-shared-secret-of-at-least-32-characters!!'


def token(secret=SECRET, lifetime=300, iat=None, **claims):
    iat = int(time.time()) if iat is None else iat
    return jwt.encode({'iat': iat, 'exp': iat + lifetime, 'code': str(uuid.uuid4()), **claims}, secret,
                      algorithm='HS256')


@pytest.fixture
def client(monkeypatch):
    from sigcare_quality import api
    monkeypatch.setenv('SIGCARE_FEEDBACK_ENABLED', 'true')
    monkeypatch.setenv('SIGCARE_FEEDBACK_JWT_SECRET', SECRET)
    eng = engine()
    reset_engine(eng)
    yield TestClient(api.app), eng
    reset_engine(None)


def post(c, body, tok=None, **kw):
    return c.post('/api/v1/feedback', json=body, headers={'ACCESS-TOKEN': tok or token(**kw)})


def test_accepts_an_approved_record(client):
    c, eng = client
    run(eng, prescription())
    sent = eng.get_extraction('job-001')['output']
    res = post(c, feedback('fb-1', record=copy.deepcopy(sent)))
    assert res.status_code == 200
    body = res.json()
    assert body['status'] == 'accepted' and body['outcome'] == 'approved_unchanged' and body['effect'] == 'counted'
    status = c.get('/api/v1/feedback/fb-1', headers={'ACCESS-TOKEN': token()}).json()
    assert status['effect'] == 'counted' and 'approved_record_json' not in status


def test_batch_reports_each_record(client):
    c, eng = client
    run(eng, prescription(**UNKNOWN))
    sent = eng.get_extraction('job-001')['output']
    fixed = copy.deepcopy(sent)
    fixed['prisoner_number'] = 'A1234BC'
    res = post(c, {'feedback': [feedback('fb-1', record=fixed), feedback('fb-1', record=fixed),
                                feedback('fb-2', 'missing-001', {'patient_name': 'x'}),
                                {'feedback_id': 'fb-3'}]})
    assert res.status_code == 207
    body = res.json()
    assert body['summary'] == {'accepted': 1, 'duplicate': 1, 'rejected': 2}
    assert body['results'][0]['effect'] == 'correction_collected'
    status = c.get('/api/v1/feedback/fb-1', headers={'ACCESS-TOKEN': token()}).json()
    assert status['relearning'] == 'queued'


@pytest.mark.parametrize('kind', ['missing', 'wrong_secret', 'expired', 'too_long', 'future', 'replayed'])
def test_rejects_bad_tokens(client, kind):
    c, eng = client
    run(eng, prescription())
    body = feedback('fb-1', record={'patient_name': 'Mr John Smith'})
    if kind == 'missing':
        res = c.post('/api/v1/feedback', json=body)
    elif kind == 'wrong_secret':
        res = post(c, body, tok=token(secret='x' * 40))
    elif kind == 'expired':
        res = post(c, body, tok=token(iat=int(time.time()) - 1000, lifetime=300))
    elif kind == 'too_long':
        res = post(c, body, tok=token(lifetime=3600))
    elif kind == 'future':
        res = post(c, body, tok=token(iat=int(time.time()) + 600))
    else:
        tok = token()
        assert post(c, body, tok=tok).status_code == 200
        res = post(c, feedback('fb-2', record={'patient_name': 'x'}), tok=tok)
    assert res.status_code == 401


def test_disabled_and_unconfigured(monkeypatch, client):
    c, _ = client
    monkeypatch.setenv('SIGCARE_FEEDBACK_JWT_SECRET', 'short')
    assert post(c, {}).status_code == 503
    monkeypatch.setenv('SIGCARE_FEEDBACK_ENABLED', 'false')
    assert post(c, {}).status_code == 503


def test_validation_and_unknown_extraction_status_codes(client):
    c, eng = client
    assert post(c, {'feedback_id': 'fb-1'}).status_code == 400
    assert post(c, feedback('fb-2', 'nope-001', {'patient_name': 'x'})).status_code == 404
    assert c.post('/api/v1/feedback', content=b'not json',
                  headers={'ACCESS-TOKEN': token(), 'Content-Type': 'application/json'}).status_code == 400


def test_issuer_is_enforced_when_configured(client, monkeypatch):
    c, eng = client
    monkeypatch.setenv('SIGCARE_FEEDBACK_JWT_ISSUER', 'healthya')
    run(eng, prescription())
    sent = eng.get_extraction('job-001')['output']
    assert post(c, feedback('fb-1', record=sent)).status_code == 401
    assert post(c, feedback('fb-1', record=sent), iss='healthya').status_code == 200


def test_cli_approve_and_submit(tmp_path, monkeypatch, capsys):
    from prescription_ocr.templates import cli
    from prescription_ocr.templates.crypto import Cipher
    from prescription_ocr.templates.store import EncryptedFileStore
    cipher = Cipher(b'k' * 32)
    eng = engine(store=EncryptedFileStore(tmp_path / 'store', cipher))
    reset_engine(eng)
    try:
        run(eng, prescription())
        assert cli.main(['feedback', 'approve', '--extraction-id', 'job-001', '--by', 'jsmith']) == 0
        assert '"effect": "counted"' in capsys.readouterr().out
        path = tmp_path / 'fb.json'
        path.write_text('{"feedback_id": "fb-x", "extraction_id": "nope-001", "approved_by": "a", '
                        '"approved_record": {"patient_name": "x"}}')
        assert cli.main(['feedback', 'submit', str(path)]) == 1
        month = time.strftime('%Y-%m', time.gmtime())
        out = tmp_path / 'export.jsonl.enc'
        assert cli.main(['feedback', 'export', '--month', month, '--out', str(out)]) == 0
        blob = out.read_bytes()
        assert b'John Smith' not in blob                                 # encrypted by default
        assert len(cipher.decrypt(blob, out.name).decode().splitlines()) == 1
        plain = tmp_path / 'export.jsonl'
        assert cli.main(['feedback', 'export', '--month', month, '--out', str(plain), '--plaintext']) == 0
        assert 'John Smith' in plain.read_text()
        assert cli.main(['list']) == 0
        assert 'provisional' in capsys.readouterr().out
    finally:
        reset_engine(None)


def test_watcher_housekeeping_is_a_no_op_when_templates_are_off(tmp_path):
    from sigcare_quality.s3_watcher import S3Watcher, WatcherConfig
    reset_engine(None)
    watcher = S3Watcher(WatcherConfig(bucket='b', work_dir=tmp_path), s3=object())
    assert watcher.template_housekeeping(force=True) is None


def test_watcher_runs_housekeeping_on_its_interval(tmp_path, monkeypatch):
    from sigcare_quality import s3_watcher
    eng = engine()
    reset_engine(eng)
    calls = []
    monkeypatch.setattr(eng, 'housekeeping', lambda remapper=None: calls.append(1) or
                        {'promoted': [], 'still_provisional': 0, 'stale_alerts': [], 'relearned': []})
    try:
        watcher = s3_watcher.S3Watcher(s3_watcher.WatcherConfig(bucket='b', work_dir=tmp_path), s3=object())
        assert watcher.template_housekeeping() is not None
        assert watcher.template_housekeeping() is None          # within the hour
        assert watcher.template_housekeeping(force=True) is not None
        assert len(calls) == 2
    finally:
        reset_engine(None)


# --------------------------------------------------------------------------- body = the approved output itself
def test_approved_prescription_record_is_accepted_as_is(client):
    c, eng = client
    run(eng, prescription())
    record = copy.deepcopy(eng.get_extraction('job-001')['output'])      # exactly what was delivered
    res = post(c, record)
    assert res.status_code == 200 and res.json()['status'] == 'accepted'
    assert res.json()['extraction_id'] == 'job-001' and res.json()['outcome'] == 'approved_unchanged'
    again = post(c, record)                                               # same approval resent
    assert again.json()['status'] == 'duplicate'
    record['prisoner_number'] = 'A9999ZZ'                                 # user edited it again later
    assert post(c, record).json()['status'] == 'accepted'


def test_job_result_with_several_prescriptions(client):
    c, eng = client
    run(eng, prescription(), 'jobq-001')
    run(eng, prescription(name='Ms Jane Doe'), 'jobq-002')
    body = {'job_id': 'jobq', 'approved_by': 'user-7',
            'results': [{'prescription_number': 1, 'prescription': eng.get_extraction('jobq-001')['output']},
                        {'prescription_number': 2, 'extraction_id': 'jobq-002',
                         'prescription': eng.get_extraction('jobq-002')['output']}]}
    res = post(c, body)
    assert res.status_code == 207 and res.json()['summary'] == {'accepted': 2, 'duplicate': 0, 'rejected': 0}
    assert {r['extraction_id'] for r in res.json()['results']} == {'jobq-001', 'jobq-002'}


def test_unknown_or_unrecognisable_records_are_rejected(client):
    c, eng = client
    run(eng, prescription())
    record = copy.deepcopy(eng.get_extraction('job-001')['output'])
    record['prescription_location'] = 's3://b/split/never-seen.pdf'
    assert post(c, record).status_code == 404
    assert post(c, {'something': 'else'}).status_code == 400


def test_feedback_switch_turns_the_webhook_off(client, monkeypatch):
    c, eng = client
    monkeypatch.setenv('SIGCARE_FEEDBACK_ENABLED', 'false')
    run(eng, prescription())
    assert post(c, eng.get_extraction('job-001')['output']).status_code == 503
