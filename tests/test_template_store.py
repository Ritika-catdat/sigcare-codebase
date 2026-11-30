"""Encrypted local template store, key handling, retention, and no personal data in templates."""
import copy
import multiprocessing
import os
import stat
import time
from datetime import timedelta

import pytest

from prescription_ocr.document_parser import Document
from prescription_ocr.templates import lifecycle as lc
from prescription_ocr.templates.crypto import Cipher, EncryptionConfigError, cipher_from_env, generate_key
from prescription_ocr.templates.engine import reset_engine
from prescription_ocr.templates.feedback import FeedbackService, Relearner
from prescription_ocr.templates.fingerprint import is_personal, label_inventory
from prescription_ocr.templates.store import EncryptedFileStore, LocalBackend, Put, Update
from template_fixtures import FakeNova, Form, prescription
from test_templates_feedback import UNKNOWN, engine, feedback, run

KEY = b'0123456789abcdef0123456789abcdef'
PATIENT_VALUES = (b'John Smith', b'A1234BC', b'19 Dec 1990', b'Paracetamol', b'Jane Doe', b'B9876ZZ')


def store(tmp_path, key=KEY, previous=()):
    return EncryptedFileStore(tmp_path / 'store', Cipher(key, previous))


def all_files(root):
    return [p for p in root.rglob('*') if p.is_file()]


# --------------------------------------------------------------------------- encryption at rest
def test_nothing_is_written_in_plain_text_and_names_reveal_nothing(tmp_path):
    eng = engine(store=store(tmp_path))
    out, meta = run(eng, prescription(**UNKNOWN))
    run(eng, prescription(name='Ms Jane Doe', prisoner='B9876ZZ', **UNKNOWN), 'job-002')
    fixed = copy.deepcopy(out)
    fixed['prisoner_number'] = 'A1234BC'
    FeedbackService(eng).submit(feedback('fb-1', record=fixed))
    files = all_files(tmp_path / 'store')
    assert {p.parent.name for p in files if p.suffix == '.enc'} >= {'store', 'ledger', 'feedback-index'}
    dated = [p for p in files if 'feedback' in p.relative_to(tmp_path / 'store').parts[:1]]
    assert len(dated) == 1 and dated[0].name.startswith('job-001-')       # feedback/<yyyy>/<MMM>/<dd>/
    for path in files:
        data = path.read_bytes()
        assert not any(v in data for v in PATIENT_VALUES), path
        assert b'Inmate Ref' not in data and b'tpl_' not in data and b'job-001' not in data, path
        if path.suffix == '.enc':
            assert data[:4] == b'SGT1'
        for ident in ('fb-1', meta['template_id']):
            assert ident not in path.name
        if path not in dated:                     # only dated feedback files carry the extraction id
            assert 'job-001' not in path.name and 'job-002' not in path.name


def test_store_survives_restart_and_wrong_key_is_rejected(tmp_path):
    eng = engine(store=store(tmp_path))
    _, meta = run(eng, prescription())
    again = store(tmp_path)
    assert again.get(f"TEMPLATE#{meta['template_id']}", 'V#0001')['status'] == 'provisional'
    with pytest.raises(Exception):
        store(tmp_path, key=b'x' * 32).verify()


def test_files_cannot_be_swapped(tmp_path):
    s = store(tmp_path)
    s.put({'pk': 'EXTRACTION#a', 'sk': 'SNAPSHOT', 'v': 1})
    s.put({'pk': 'EXTRACTION#b', 'sk': 'SNAPSHOT', 'v': 2})
    a, b = sorted((tmp_path / 'store' / 'ledger').glob('*.enc'))
    data_a = a.read_bytes()
    a.write_bytes(b.read_bytes())
    b.write_bytes(data_a)
    with pytest.raises(Exception):
        s.get('EXTRACTION#a', 'SNAPSHOT')


def test_permissions_are_owner_only(tmp_path):
    s = store(tmp_path)
    s.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'status': 'provisional'})
    s.put({'pk': 'FEEDBACK#f', 'sk': 'FEEDBACK', 'x': 1})
    assert stat.S_IMODE((tmp_path / 'store').stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / 'store' / '.lock').stat().st_mode) == 0o600
    for path in (tmp_path / 'store').rglob('*.enc'):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# --------------------------------------------------------------------------- keys
def test_no_key_means_no_start(tmp_path, monkeypatch):
    from prescription_ocr.templates import check_configuration
    reset_engine(None)
    monkeypatch.setenv('SIGCARE_TEMPLATES_ENABLED', 'true')
    monkeypatch.setenv('SIGCARE_TEMPLATE_STORE', 'local')
    monkeypatch.setenv('SIGCARE_TEMPLATE_DIR', str(tmp_path / 'store'))
    for name in ('SIGCARE_TEMPLATE_ENCRYPTION_KEY', 'SIGCARE_TEMPLATE_KMS_KEY_ID'):
        monkeypatch.delenv(name, raising=False)
    try:
        with pytest.raises(EncryptionConfigError):
            check_configuration()
        assert not (tmp_path / 'store' / 'templates.json.enc').exists()
        monkeypatch.setenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', generate_key())
        check_configuration()                              # starts once a key is set
    finally:
        reset_engine(None)


@pytest.mark.parametrize('env, message', [
    ({'SIGCARE_TEMPLATE_ENCRYPTION_KEY': 'not-base64!!'}, 'base64'),
    ({'SIGCARE_TEMPLATE_ENCRYPTION_KEY': 'c2hvcnQ='}, '32 bytes'),
    ({'SIGCARE_TEMPLATE_ENCRYPTION_KEY': generate_key(), 'SIGCARE_TEMPLATE_KMS_KEY_ID': 'alias/x'}, 'not both'),
])
def test_bad_key_settings(tmp_path, monkeypatch, env, message):
    for name in ('SIGCARE_TEMPLATE_ENCRYPTION_KEY', 'SIGCARE_TEMPLATE_KMS_KEY_ID',
                 'SIGCARE_TEMPLATE_ENCRYPTION_KEY_PREVIOUS'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(EncryptionConfigError) as err:
        cipher_from_env(LocalBackend(tmp_path))
    assert message in str(err.value)


def test_key_rotation_with_previous_key_and_rekey(tmp_path):
    new_key = b'N' * 32
    old = store(tmp_path)
    old.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'status': 'active'})
    old.put({'pk': 'EXTRACTION#e', 'sk': 'SNAPSHOT', 'v': 1})
    rotated = store(tmp_path, key=new_key, previous=(KEY,))
    assert rotated.get('EXTRACTION#e', 'SNAPSHOT')['v'] == 1
    assert rotated.rekey() == 2
    only_new = store(tmp_path, key=new_key)
    assert only_new.get('TEMPLATE#t', 'V#0001')['status'] == 'active'
    assert only_new.get('EXTRACTION#e', 'SNAPSHOT')['v'] == 1


class FakeKMS:
    def __init__(self):
        self.generated = 0

    def generate_data_key(self, KeyId, KeySpec):
        self.generated += 1
        key = os.urandom(32)
        return {'Plaintext': key, 'CiphertextBlob': b'wrapped:' + key}

    def decrypt(self, CiphertextBlob, KeyId):
        return {'Plaintext': CiphertextBlob[len(b'wrapped:'):]}


def test_kms_envelope_key_is_created_once_and_reused(tmp_path, monkeypatch):
    monkeypatch.delenv('SIGCARE_TEMPLATE_ENCRYPTION_KEY', raising=False)
    monkeypatch.setenv('SIGCARE_TEMPLATE_KMS_KEY_ID', 'alias/sigcare-templates')
    kms = FakeKMS()
    first = EncryptedFileStore(tmp_path / 'store', cipher_from_env(LocalBackend(tmp_path / 'store'), kms_client=kms))
    first.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'status': 'active'})
    second = EncryptedFileStore(tmp_path / 'store', cipher_from_env(LocalBackend(tmp_path / 'store'),
                                                                    kms_client=kms))
    assert second.get('TEMPLATE#t', 'V#0001')['status'] == 'active'
    assert kms.generated == 1
    assert stat.S_IMODE((tmp_path / 'store' / 'datakey.kms').stat().st_mode) == 0o600


# --------------------------------------------------------------------------- api + worker containers
def _bump(directory, n):
    s = EncryptedFileStore(directory, Cipher(KEY))
    for _ in range(n):
        s.update(Update('TEMPLATE#t', 'V#0001', add={'reviewed_docs': 1}))


def test_two_processes_share_the_store_without_losing_writes(tmp_path):
    s = store(tmp_path)
    s.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'reviewed_docs': 0})
    ctx = multiprocessing.get_context('fork')
    procs = [ctx.Process(target=_bump, args=(tmp_path / 'store', 25)) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert all(p.exitcode == 0 for p in procs)
    assert s.get('TEMPLATE#t', 'V#0001')['reviewed_docs'] == 100


def test_changes_from_another_process_are_seen(tmp_path):
    a, b = store(tmp_path), store(tmp_path)
    a.put({'pk': 'TEMPLATE#t', 'sk': 'V#0001', 'status': 'provisional', 'gsi1pk': 'STATUS#provisional'})
    assert b.get('TEMPLATE#t', 'V#0001')['status'] == 'provisional'
    assert [i['pk'] for i in b.query_gsi1('STATUS#provisional')] == ['TEMPLATE#t']
    b.transact([Put({'pk': 'LAYOUT#x', 'sk': 'LOCK', 'template_id': 't'}, if_absent=True)])
    assert a.get('LAYOUT#x', 'LOCK')['template_id'] == 't'


# --------------------------------------------------------------------------- retention
def test_expired_ledger_and_old_feedback_are_deleted(tmp_path):
    eng = engine(store=store(tmp_path))
    out, meta = run(eng, prescription(), 'job-001')
    run(eng, prescription(name='Ms Jane Doe'), 'job-002')
    FeedbackService(eng).submit(feedback('fb-1', record=copy.deepcopy(out)))
    s = eng.store
    s.update(Update('EXTRACTION#job-002', 'SNAPSHOT', set={'ttl': int(time.time()) - 10}))
    s.update(Update('FEEDBACK#fb-1', 'FEEDBACK', set={'received_at': lc.iso(lc.now_utc() - timedelta(days=400))}))
    summary = eng.housekeeping()
    assert summary['purged'] == {'ledger': 1, 'feedback': 1}
    assert s.get('EXTRACTION#job-002', 'SNAPSHOT') is None and s.get('FEEDBACK#fb-1', 'FEEDBACK') is None
    assert s.get('EXTRACTION#job-001', 'SNAPSHOT') is not None
    assert s.get(f"TEMPLATE#{meta['template_id']}", 'V#0001') is not None   # templates are kept


# --------------------------------------------------------------------------- no personal data in templates
@pytest.mark.parametrize('text, personal', [
    ('Patient Name', False), ('Inmate Ref', False), ('Drug Name', False), ('Prison Ref', False),
    ('Mr John Smith', True), ('Dr A Jones', True), ('A1234BC', True), ('19 Dec 1990', True),
    ('j.smith@nhs.net', True), ('John Smith', False),
])
def test_personal_text_rules_without_page_values(text, personal):
    assert is_personal(text) is personal


def test_names_and_values_printed_as_headings_or_labels_are_not_collected():
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.title('John Smith', .30, .06)                                   # name printed as a heading
    f.title('Mr John Smith', .60, .06)
    f.line('Patient Name: John Smith', .08, .10)
    f.line('John Smith: see notes', .08, .13)                         # value printed as a label
    f.line('Prisoner Number: A1234BC', .08, .16)
    texts = {i['text'] for i in label_inventory(Document(f.response()))}
    assert texts == {'HMP Example Healthcare', 'Patient Name', 'Prisoner Number'}


def test_templates_hold_no_patient_values_for_any_layout():
    eng = engine(FakeNova({'Inmate Ref': ('patient', 'prisoner_number'),
                           'Medicine': ('tables', 'in_possession_medicines', 'drug_name')}))
    layouts = [dict(), dict(UNKNOWN), dict(prisoner_label='Prison Ref', prisoner_below=True),
               dict(site='Mr John Smith Healthcare')]
    for i, layout in enumerate(layouts):
        run(eng, prescription(**layout), f'job-{i:03d}')
    import json
    for status in ('provisional', 'active', 'suspect', 'superseded'):
        for t in eng.store.query_gsi1(f'STATUS#{status}'):
            text = json.dumps(t)
            for value in PATIENT_VALUES:
                assert value.decode() not in text
            assert 'Mr John Smith' not in text


def test_relearning_never_takes_a_name_as_a_label_and_sends_nova_no_values():
    # The prisoner number sits under a line that is the patient's name, not a label.
    f = Form()
    f.title('HMP Example Healthcare', .30, .03)
    f.line('Patient Name: Mr John Smith', .08, .10)
    f.line('Date of Birth: 19 Dec 1990', .08, .13)
    f.line('Mr John Smith', .08, .16)
    f.line('A1234BC', .08, .178)
    f.title('In Possession Medication', .08, .22, layout='LAYOUT_SECTION_HEADER')
    f.table(['Drug Name', 'Dose', 'Start Date', 'Days Duration', 'Quantity'],
            [['Paracetamol 500mg tablets', '1 tablet', '01 Nov 2026', '28', '28 tablet']], .08, .25,
            widths=[.26, .14, .14, .14, .14])
    response = f.response()
    nova = FakeNova()
    eng = engine(nova)
    out, meta = run(eng, response)
    fixed = copy.deepcopy(out)
    fixed['prisoner_number'] = 'A1234BC'
    FeedbackService(eng).submit(feedback('fb-1', record=fixed))
    calls_before = nova.map_calls
    result = Relearner(eng, lambda loc: response).retrain_windows()[0]
    assert result['unresolved'] == ['prisoner_number']
    latest = eng.latest_version(meta['template_id'])
    assert 'prisoner_number' not in latest['anchors']
    assert 'John Smith' not in str(latest)
    assert 'John Smith' not in str(eng.store.scan('EVIDENCE#'))
    # Nova was asked about the field by name only
    assert nova.map_calls == calls_before + 1 and nova.last_hints == ['prisoner_number']
    assert 'A1234BC' not in str(nova.last_inventory) and 'John Smith' not in str(nova.last_inventory)
