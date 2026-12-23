"""Template repository, Nova Lite mapping, lifecycle and the approved-record feedback loop."""
import copy
import json
import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from prescription_ocr.document_parser import Document
from prescription_ocr.output_contract import build_output
from prescription_ocr.prescription_extractor import extract
from prescription_ocr.templates import lifecycle as lc
from prescription_ocr.templates.config import TemplateConfig
from prescription_ocr.templates.engine import TemplateEngine, reset_engine, version_sk
from prescription_ocr.templates.feedback import (ExtractionNotFound, FeedbackService, FeedbackValidationError,
                                                 Relearner, diff_records)
from prescription_ocr.templates.store import MemoryStore, Update
from template_fixtures import FakeNova, prescription

CFG = TemplateConfig(enabled=True, store_dir='', relearn_mode='immediate', feedback_enabled=True)
UNKNOWN = dict(prisoner_label='Inmate Ref', drug_header='Medicine')
NOVA_FOR_UNKNOWN = {'Inmate Ref': ('patient', 'prisoner_number'),
                    'Medicine': ('tables', 'in_possession_medicines', 'drug_name')}


def engine(nova=None, cfg=CFG, store=None):
    eng = TemplateEngine(cfg, store=store or MemoryStore(), nova=nova)
    if nova is None:
        eng.cfg = replace(cfg, nova_enabled=False)
    return eng


def run(eng, response, extraction_id='job-001', record=True):
    """Extract like textract_integration does: extract -> build_output -> learned rules -> ledger."""
    # As the pipeline does: the prescription number is the extraction id's last part (job-001 -> 1).
    number = int(extraction_id.rsplit('-', 1)[-1]) if extraction_id.rsplit('-', 1)[-1].isdigit() else 1
    source = {'prescription_id': extraction_id, 'bucket': 'b', 'key': f'{extraction_id}.pdf',
              'prescription_number': number, 'prescription_location': f's3://b/split/{extraction_id}.pdf'}
    internal = extract(response, source, templates=eng)
    raw = build_output(internal, Document(response), internal['extraction_metadata']['handwriting'], source, 'b', 'k')
    match = internal['extraction_metadata']['_template_match']
    out, changes = eng.apply_learned(raw, match)
    if record:
        eng.record_extraction(extraction_id, match, out, source, raw_output=raw, learned_changes=changes)
    return out, internal['extraction_metadata']['template']


def feedback(fid, extraction_id='job-001', record=None, **extra):
    return {'feedback_id': fid, 'extraction_id': extraction_id, 'approved_by': 'jsmith',
            'approved_record': record if record is not None else {}, **extra}


def age_window(eng, template_id, days):
    """Move a template's review window back in time."""
    eng.store.update(Update(f'WINDOW#{template_id}', 'WINDOW',
                            set={'started_at': lc.iso(lc.now_utc() - timedelta(days=days))}))


def correct(eng, fid, extraction_id='job-001', prisoner='A1234BC'):
    """Approve the record with the prisoner number filled in (a template correction)."""
    fixed = copy.deepcopy(eng.get_extraction(extraction_id)['output'])
    fixed['prisoner_number'] = prisoner
    return FeedbackService(eng).submit(feedback(fid, extraction_id, fixed), 'cli')


def approve_as_sent(eng, fid, extraction_id='job-001'):
    sent = eng.get_extraction(extraction_id)['output']
    return FeedbackService(eng).submit(feedback(fid, extraction_id, copy.deepcopy(sent)), 'cli')


# --------------------------------------------------------------------------- off by default
def test_extraction_is_unchanged_without_templates():
    response = prescription(**UNKNOWN)
    internal = extract(response, {'prescription_id': 'x'})
    assert 'template' not in internal['extraction_metadata']
    assert '_template_match' not in internal['extraction_metadata']


def test_engine_is_off_unless_enabled(monkeypatch):
    from prescription_ocr.templates import get_engine
    reset_engine(None)
    monkeypatch.delenv('SIGCARE_TEMPLATES_ENABLED', raising=False)
    assert get_engine() is None


# --------------------------------------------------------------------------- new template
def test_new_template_is_saved_provisional_and_output_flagged():
    eng = engine()
    out, meta = run(eng, prescription())
    assert meta['new_template'] and meta['template_status'] == 'provisional' and meta['match_route'] == 'new'
    assert out['flag_for_review']
    assert out['review_reason'][0].startswith('New template: outputs are reviewed')
    assert not any('tpl_' in r for r in out['review_reason'])          # no template id in the output
    t = eng.get_template(meta['template_id'], 1)
    assert t['status'] == 'provisional' and t['mapping_source'] == 'rules'
    # labels the rules know are mapped without Nova; no patient values are stored in the template
    assert set(t['anchors']) >= {'name', 'date_of_birth', 'prisoner_number'}
    stored = json.dumps(t)
    assert 'John Smith' not in stored and 'A1234BC' not in stored and 'Paracetamol' not in stored


def test_same_form_with_other_patient_reuses_template_without_nova():
    nova = FakeNova()
    eng = engine(nova)
    _, first = run(eng, prescription(), 'job-001')
    _, second = run(eng, prescription(name='Ms Jane Doe', dob='02 Feb 1985', prisoner='B9876ZZ',
                                      drugs=(('Sertraline 50mg tablets', '1 daily'), ('Laxido sachets', '1 bd'))),
                    'job-002')
    assert second['template_id'] == first['template_id'] and not second['new_template']
    assert second['match_route'] in ('exact', 'strong')
    assert nova.map_calls == 0 and nova.confirm_calls == 0


def test_nova_maps_labels_the_rules_do_not_know():
    # Rules alone: prisoner number missing and the drug lands in medication_type.
    baseline_internal = extract(prescription(**UNKNOWN), {'prescription_id': 'x'})
    assert baseline_internal['patient']['prisoner_number']['value'] is None
    nova = FakeNova(NOVA_FOR_UNKNOWN)
    eng = engine(nova)
    out, meta = run(eng, prescription(**UNKNOWN))
    assert nova.map_calls == 1
    assert out['prisoner_number'] == 'A1234BC'
    assert out['in_possession'][0]['drug_name'] == 'Paracetamol 500mg tablets'
    assert out['in_possession'][0]['medication_type'] == ''
    t = eng.get_template(meta['template_id'], 1)
    assert t['mapping_source'] == 'rules+nova'
    assert t['patient_aliases'] == {'prisoner_number': ['Inmate Ref']}
    assert t['table_aliases'] == {'in_possession_medicines': {'drug_name': ['Medicine']}}


def test_nova_failure_still_creates_template_and_says_so():
    eng = engine(FakeNova(fail=True))
    out, meta = run(eng, prescription(**UNKNOWN))
    assert meta['new_template']
    assert any('Nova Lite unavailable' in r for r in out['review_reason'])
    assert eng.get_template(meta['template_id'], 1)['mapping_source'] == 'rules'


def test_value_below_label_is_read_from_template_anchor():
    layout = dict(prisoner_label='Prison Ref', prisoner_below=True)
    nova = FakeNova({'Prison Ref': ('patient', 'prisoner_number', 'below')})
    eng = engine(nova)
    # "Prison Ref" alone on a line is not collected as a label, so the first pass cannot map it ...
    out, meta = run(eng, prescription(**layout))
    assert out['prisoner_number'] == ''
    # ... until feedback teaches it (see test_relearning_reads_unlabelled_value_below_label).


def test_ambiguous_match_is_confirmed_by_nova():
    nova = FakeNova(match=lambda candidates: candidates[0][0])
    eng = engine(nova, cfg=replace(CFG, match_strong=.999, match_min=.5))
    _, first = run(eng, prescription(), 'job-001')
    _, second = run(eng, prescription(drug_header='Medicine Name'), 'job-002')
    assert nova.confirm_calls == 1
    assert second['template_id'] == first['template_id'] and second['match_route'] == 'nova_confirmed'


def test_ambiguous_match_rejected_by_nova_creates_new_template():
    nova = FakeNova(match=None)
    eng = engine(nova, cfg=replace(CFG, match_strong=.999, match_min=.5))
    _, first = run(eng, prescription(), 'job-001')
    _, second = run(eng, prescription(drug_header='Medicine Name'), 'job-002')
    assert second['new_template'] and second['template_id'] != first['template_id']


def test_parallel_extractions_of_a_new_form_create_one_template():
    eng = engine()
    metas, errors = [], []

    def work(i):
        try:
            metas.append(run(eng, prescription(name=f'Mr Person {chr(65 + i)}'), f'job-{i:03d}')[1])
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len({m['template_id'] for m in metas}) == 1
    assert sum(m['new_template'] for m in metas) == 1


def test_template_store_failure_does_not_break_extraction():
    class Broken(MemoryStore):
        def get(self, pk, sk):
            raise RuntimeError('store down')
    eng = engine(store=Broken())
    out, meta = run(eng, prescription(), record=False)
    assert out['patient_name'] == 'Mr John Smith'
    assert meta['match_route'] == 'error'
    assert any('Template check could not run' in r for r in out['review_reason'])


# --------------------------------------------------------------------------- comparison
def test_diff_classifies_mapping_ocr_handwriting_and_rows():
    sent = {'patient_name': 'Mr John Smith', 'prisoner_number': '', 'date_of_birth': '19 Dec 1990',
            'site_name': 'HMP X',
            'in_possession': [{'drug_name': 'Sertra1ine 50mg', 'dose': '28 day(s) [handwritten: 7]'},
                              {'drug_name': 'Laxido', 'dose': '1 bd'}]}
    approved = {'patient_name': 'Mr John Smith', 'prisoner_number': 'A1234BC', 'date_of_birth': '19 Dec 1990',
                'site_name': 'HMP Y',
                'in_possession': [{'drug_name': 'Sertraline 50mg', 'dose': '7 days'},
                                  {'drug_name': 'Laxido', 'dose': '1 bd'},
                                  {'drug_name': 'Gaviscon', 'dose': '10ml'}]}
    diffs = {(d['section'], d['field'], d['kind']): d['category'] for d in diff_records(sent, approved)}
    assert diffs[('patient', 'prisoner_number', 'added')] == 'mapping'
    assert diffs[('in_possession', 'drug_name', 'modified')] == 'ocr'
    assert diffs[('in_possession', 'dose', 'modified')] == 'handwriting'
    assert diffs[('in_possession', None, 'row_added')] == 'mapping'
    assert diffs[('document', 'site_name', 'modified')] in ('other', 'ocr')


def test_diff_ignores_fields_not_sent_back_and_case_or_spacing():
    sent = {'patient_name': 'MR JOHN  SMITH', 'prisoner_number': 'A1234BC', 'in_possession': [{'drug_name': 'X'}]}
    assert diff_records(sent, {'patient_name': 'Mr John Smith'}) == []


# --------------------------------------------------------------------------- lifecycle through feedback
def test_twenty_unchanged_approvals_promote_before_seven_days():
    eng = engine()
    for i in range(20):
        _, meta = run(eng, prescription(name=f'Mr Person {i}'), f'job-{i:03d}')
    results = [approve_as_sent(eng, f'fb-{i}', f'job-{i:03d}') for i in range(20)]
    assert all(r['effect'] == 'counted' and r['outcome'] == 'approved_unchanged' for r in results)
    assert results[18]['template_status'] == 'provisional'
    assert results[19]['template_status'] == 'active' and results[19]['promoted_by'] == 'fast_track'
    out, meta = run(eng, prescription(name='Ms Later'), 'job-100')
    assert meta['template_status'] == 'active' and not any('New template' in r for r in out['review_reason'])


def test_seven_days_and_one_approval_promote():
    eng = engine()
    _, meta = run(eng, prescription())
    tid = meta['template_id']
    age_window(eng, tid, 8)
    assert eng.housekeeping()['promoted'] == []                      # strict: no feedback yet
    result = approve_as_sent(eng, 'fb-1')
    assert result['template_status'] == 'active' and result['promoted_by'] == 'review_window'
    assert result['review_window']['state'] == 'closed'
def test_ocr_only_corrections_count_as_approval():
    eng = engine()
    run(eng, prescription(drugs=(('Sertra1ine 50mg tablets', '1 daily'),)))
    sent = eng.get_extraction('job-001')['output']
    approved = copy.deepcopy(sent)
    approved['in_possession'][0]['drug_name'] = 'Sertraline 50mg tablets'
    result = FeedbackService(eng).submit(feedback('fb-1', record=approved))
    assert result['effect'] == 'counted' and result['outcome'] == 'approved_with_other_corrections'
    assert result['change_counts']['ocr'] == 1


def test_correction_on_new_template_is_collected_and_retrained_at_once():
    eng = engine()
    response = prescription(**UNKNOWN)
    _, meta = run(eng, response)
    tid = meta['template_id']
    out2, _ = run(eng, prescription(name='Ms Jane Doe', prisoner='B9876ZZ', **UNKNOWN), 'job-002')
    result = correct(eng, 'fb-1')
    # The template is not superseded: it stays in review and the correction is collected.
    assert result['effect'] == 'correction_collected' and result['template_status'] == 'provisional'
    assert result['review_window'] == {**result['review_window'], 'state': 'open', 'feedback': 1, 'corrections': 1,
                                       'approvals': 0, 'retraining': 'queued', 'feedback_limit': 20}
    assert eng.store.query_gsi1('REMAP#PENDING') == []              # not the queued (active template) path
    assert [w['template_id'] for w in eng.store.query_gsi1('RETRAIN#PENDING')] == [tid]
    out3, meta3 = run(eng, prescription(name='Mr Other', **UNKNOWN), 'job-003')
    assert meta3['template_version'] == 1 and out3['flag_for_review']
    assert any('1 feedback(s) so far, 1 with corrections' in r for r in out3['review_reason'])

    # Retraining runs straight away (the worker checks every poll), on everything collected so far.
    reads = []
    relearner = Relearner(eng, lambda loc: reads.append(loc) or response)
    [first] = relearner.retrain_windows()
    assert first['status'] == 'retrained' and first['new_version'] == 2 and first['documents'] == 1
    assert eng.get_template(tid, 1)['status'] == 'superseded'
    v2 = eng.get_template(tid, 2)
    assert v2['status'] == 'provisional' and v2['patient_aliases']['prisoner_number'] == ['Inmate Ref']
    window = eng.window(tid)
    assert window['current_version'] == 2 and window['retrain_done'] == window['retrain_requested'] == 1

    # Feedback on an output of v1 is still part of the window (not stale) and retrains again,
    # from both documents; the first document is not read again (its labels are cached).
    late = FeedbackService(eng).submit(feedback('fb-2', 'job-002', {**copy.deepcopy(out2),
                                                                     'prisoner_number': 'B9876ZZ'}))
    assert late['effect'] == 'correction_collected' and late['review_window']['feedback'] == 2
    [second] = relearner.retrain_windows()
    assert second['documents'] == 2 and second['status'] == 'unchanged'      # v2 already reads it right
    assert reads == ['s3://b/split/job-001.pdf', 's3://b/split/job-002.pdf']
    # The window did not restart: still under review, with the same start.
    assert eng.window(tid)['started_at'] == window['started_at']
    out4, meta4 = run(eng, prescription(name='Ms Fourth', prisoner='D4444DD', **UNKNOWN), 'job-004')
    assert meta4['template_version'] == 2 and out4['prisoner_number'] == 'D4444DD' and out4['flag_for_review']
    assert any(r.startswith('New template: ') for r in out4['review_reason'])
def test_duplicate_feedback_and_unknown_extraction():
    eng = engine()
    run(eng, prescription())
    first = approve_as_sent(eng, 'fb-1')
    again = approve_as_sent(eng, 'fb-1')
    assert first['status'] == 'accepted' and again['status'] == 'duplicate'
    assert eng.get_template(first['template_id'], 1)['reviewed_docs'] == 1
    with pytest.raises(ExtractionNotFound):
        FeedbackService(eng).submit(feedback('fb-2', 'nope-001', {'patient_name': 'x'}))


@pytest.mark.parametrize('bad, message', [
    ({'feedback_id': ''}, 'feedback_id'),
    ({'approved_record': {}}, 'approved_record'),
    ({'extraction_id': None}, 'extraction_id'),
    ({'approved_at': '2099-01-01T00:00:00Z'}, 'future'),
    ({'approved_at': '2026-11-27T10:00:00'}, 'timezone'),
])
def test_feedback_validation(bad, message):
    eng = engine()
    payload = {**feedback('fb-1', record={'patient_name': 'x'}), **bad}
    with pytest.raises(FeedbackValidationError) as err:
        FeedbackService(eng).submit(payload)
    assert message in str(err.value)


def test_job_id_and_prescription_number_identify_the_extraction():
    eng = engine()
    run(eng, prescription(), 'abc123-004')
    sent = eng.get_extraction('abc123-004')['output']
    payload = {'feedback_id': 'fb-1', 'job_id': 'abc123', 'prescription_number': '4',
               'approved_by': 'jsmith', 'approved_record': sent}
    assert FeedbackService(eng).submit(payload)['extraction_id'] == 'abc123-004'


# --------------------------------------------------------------------------- relearning
def test_relearning_from_approved_values_fixes_the_next_extraction():
    eng = engine()
    response = prescription(**UNKNOWN)
    out, meta = run(eng, response)
    assert out['prisoner_number'] == '' and out['in_possession'][0]['drug_name'] == ''
    approved = copy.deepcopy(out)
    approved['prisoner_number'] = 'A1234BC'
    approved['in_possession'][0]['drug_name'] = 'Paracetamol 500mg tablets'
    approved['in_possession'][0]['medication_type'] = ''
    FeedbackService(eng).submit(feedback('fb-1', record=approved))

    reads = []
    summary = eng.housekeeping(remapper=Relearner(eng, lambda loc: reads.append(loc) or response))
    assert reads == ['s3://b/split/job-001.pdf']
    retrained = summary['retrained'][0]
    assert retrained['status'] == 'retrained' and retrained['new_version'] == 2
    v2 = eng.get_template(meta['template_id'], 2)
    assert v2['status'] == 'provisional' and v2['learned_from_feedback'] == ['fb-1']
    assert v2['patient_aliases']['prisoner_number'] == ['Inmate Ref']
    assert v2['table_aliases']['in_possession_medicines']['drug_name'] == ['Medicine']
    assert eng.get_template(meta['template_id'], 1)['status'] == 'superseded'

    out2, meta2 = run(eng, prescription(name='Ms Jane Doe', prisoner='B9876ZZ', **UNKNOWN), 'job-002')
    assert meta2['template_version'] == 2 and meta2['template_status'] == 'provisional'
    assert out2['prisoner_number'] == 'B9876ZZ'
    assert out2['in_possession'][0]['drug_name'] == 'Paracetamol 500mg tablets'
    assert out2['review_reason'][0].startswith('New template: ')
    assert eng.store.query_gsi1('RETRAIN#PENDING') == []
def test_relearning_reads_unlabelled_value_below_label():
    eng = engine()
    layout = dict(prisoner_label='Prison Ref', prisoner_below=True)
    response = prescription(**layout)
    out, meta = run(eng, response)
    approved = copy.deepcopy(out)
    approved['prisoner_number'] = 'A1234BC'
    FeedbackService(eng).submit(feedback('fb-1', record=approved))
    eng.housekeeping(remapper=Relearner(eng, lambda loc: response))
    v2 = eng.get_template(meta['template_id'], 2)
    assert v2['anchors']['prisoner_number']['text'] == 'Prison Ref'
    assert v2['anchors']['prisoner_number']['position'] == 'below'
    out2, meta2 = run(eng, prescription(prisoner='C5555DD', **layout), 'job-002')
    assert meta2['template_version'] == 2
    assert out2['prisoner_number'] == 'C5555DD'
    assert 'prisoner_number' in meta2['filled_from_template']


def test_retraining_failure_is_retried_then_parked_and_keeps_the_review_flag():
    eng = engine(cfg=replace(CFG, alert_topic_arn='arn:aws:sns:eu-west-2:1:t', nova_enabled=False))
    _, meta = run(eng, prescription(**UNKNOWN))
    correct(eng, 'fb-1')

    def broken(_):
        raise RuntimeError('textract down')
    relearner = Relearner(eng, broken)
    statuses = [relearner.retrain_windows()[0]['status'] for _ in range(5)]
    assert statuses == ['retry'] * 4 + ['failed'] and relearner.retrain_windows() == []
    # Past the window's end the template is still not promoted: its corrections were never learned.
    age_window(eng, meta['template_id'], 8)

    class SNS:
        sent = []

        def publish(self, **kw):
            self.sent.append(kw)
    summary = eng.housekeeping(sns_client=SNS(), remapper=relearner)
    assert summary['promoted'] == [] and summary['retrain_failed'][0]['template_id'] == meta['template_id']
    assert 'retraining failed' in SNS.sent[0]['Message']
    # New feedback queues it again.
    result = approve_as_sent(eng, 'fb-2')
    assert result['effect'] == 'recorded'                      # the window has ended: dataset only
    assert eng.get_template(meta['template_id'], 1)['status'] == 'provisional'


def test_queued_relearning_failure_on_active_template_is_retried_then_parked():
    eng = engine()
    _, meta = run(eng, prescription(**UNKNOWN))
    eng.store.update(Update(f"TEMPLATE#{meta['template_id']}", version_sk(1),
                            set={'status': 'active', 'gsi1pk': 'STATUS#active'}))
    eng.invalidate()
    run(eng, prescription(**UNKNOWN), 'job-002')
    correct(eng, 'fb-1', 'job-002')

    def broken(_):
        raise RuntimeError('textract down')
    relearner = Relearner(eng, broken)
    for _ in range(5):
        relearner.run_pending()
    assert eng.store.query_gsi1('REMAP#PENDING') == []
    assert [q['feedback_id'] for q in eng.store.query_gsi1('REMAP#FAILED')] == ['fb-1']
def test_change_on_active_template_marks_suspect_and_flags_outputs():
    eng = engine()
    _, meta = run(eng, prescription(**UNKNOWN))
    tid = meta['template_id']
    eng.store.update(Update(f'TEMPLATE#{tid}', version_sk(1),
                            set={'status': 'active', 'gsi1pk': 'STATUS#active'}))
    eng.invalidate()
    out, _ = run(eng, prescription(**UNKNOWN), 'job-002')
    approved = copy.deepcopy(out)
    approved['prisoner_number'] = 'A1234BC'
    assert FeedbackService(eng).submit(feedback('fb-1', 'job-002', approved))['template_status'] == 'suspect'
    out3, meta3 = run(eng, prescription(**UNKNOWN), 'job-003')
    assert meta3['template_status'] == 'suspect'
    assert any('correction requested' in r for r in out3['review_reason'])


def test_stale_alert_for_templates_nobody_reviews():
    class SNS:
        def __init__(self):
            self.sent = []

        def publish(self, **kw):
            self.sent.append(kw)
    eng = engine(cfg=replace(CFG, alert_topic_arn='arn:aws:sns:eu-west-2:1:t', nova_enabled=False))
    _, meta = run(eng, prescription())
    age_window(eng, meta['template_id'], 15)
    sns = SNS()
    summary = eng.housekeeping(sns_client=sns)
    assert [s['template_id'] for s in summary['stale_alerts']] == [meta['template_id']]
    assert sns.sent and meta['template_id'] in sns.sent[0]['Message']


# --------------------------------------------------------------------------- review window
def test_every_feedback_in_the_window_retrains_from_all_feedback_so_far():
    eng = engine()
    responses = {}

    def extract(i):
        response = prescription(name=f'Mr Person {chr(65 + i)}', prisoner=f'A12{i}4BC', **UNKNOWN)
        responses[f's3://b/split/job-{i:03d}.pdf'] = response
        return run(eng, response, f'job-{i:03d}')
    extract(0)
    extract(1)
    reads = []
    relearner = Relearner(eng, lambda loc: reads.append(loc) or responses[loc])
    # An approval before any correction: nothing to learn yet.
    first = approve_as_sent(eng, 'fb-0', 'job-000')
    assert first['effect'] == 'counted' and first['review_window']['retraining'] == 'not_needed'
    assert relearner.retrain_windows() == []
    # A correction retrains straight away from everything collected so far.
    correct(eng, 'fb-1', 'job-001', 'A1214BC')
    [r1] = relearner.retrain_windows()
    assert r1['status'] == 'retrained' and r1['documents'] == 2 and r1['new_version'] == 2
    # The next output (v2) reads the number; approving it retrains again, and the approval
    # votes for the label too - without waiting for the window to end.
    out2, meta2 = extract(2)
    assert meta2['template_version'] == 2 and out2['prisoner_number'] == 'A1224BC'
    result = approve_as_sent(eng, 'fb-2', 'job-002')
    assert result['effect'] == 'counted' and result['review_window']['retraining'] == 'queued'
    [r2] = relearner.retrain_windows()
    assert r2['documents'] == 3 and r2['status'] == 'unchanged'
    assert r2['learned'] == [{'field': 'prisoner_number', 'label': 'Inmate Ref', 'position': 'right',
                              'agreement': '2/2'}]
    extract(3)
    assert correct(eng, 'fb-3', 'job-003', 'A1234BC')['effect'] == 'counted'      # v2 read it right
    [r3] = relearner.retrain_windows()
    assert r3['documents'] == 4 and r3['learned'][0]['agreement'] == '3/3'
    assert sorted(reads) == sorted(responses)                      # each document read by Textract once
    window = eng.window(first['template_id'])
    assert (window['feedback'], window['approvals'], window['corrections']) == (4, 3, 1)
    assert window['retrain_requested'] == window['retrain_done'] == 3 and window['state'] == 'open'


def test_window_ends_at_twenty_feedbacks_then_promotes_after_the_last_retrain():
    eng = engine()
    response = prescription(**UNKNOWN)
    for i in range(22):
        run(eng, prescription(name=f'Mr Person {i}', **UNKNOWN), f'job-{i:03d}')
    relearner = Relearner(eng, lambda loc: response)
    results = [correct(eng, 'fb-0', 'job-000')]
    results += [approve_as_sent(eng, f'fb-{i}', f'job-{i:03d}') for i in range(1, 20)]
    assert results[18]['template_status'] == 'provisional' and 'promoted_by' not in results[18]
    # The 20th feedback ends the window, but its retraining has to finish before promotion.
    assert results[19]['review_window']['feedback'] == 20 and 'promoted_by' not in results[19]
    tid = results[0]['template_id']
    out, meta = run(eng, prescription(name='Ms Waiting', **UNKNOWN), 'job-020')
    assert meta['template_status'] == 'provisional' and out['flag_for_review']       # message retained
    [done] = relearner.retrain_windows()
    assert done['documents'] == 20 and done['promoted_by'] == 'fast_track'
    latest = eng.latest_version(tid)
    assert latest['status'] == 'active' and latest['version'] == 2
    out, meta = run(eng, prescription(name='Ms After', prisoner='Z9999ZZ', **UNKNOWN), 'job-021')
    assert meta['template_status'] == 'active' and out['prisoner_number'] == 'Z9999ZZ'
    assert not any('template' in r.lower() for r in out['review_reason'])
    # Feedback after the window: stored for the dataset only; the window's cached labels are gone.
    assert approve_as_sent(eng, 'fb-late', 'job-021')['effect'] == 'recorded'
    assert eng.store.scan('EVIDENCE#') == []


def template_reason(out):
    return next(r for r in out['review_reason'] if 'template' in r)


def test_alert_says_when_review_is_complete_and_when_retraining_has_finished():
    """Feedback target 5: five corrected feedbacks, then a new prescription of the same form."""
    eng = engine(cfg=replace(CFG, fast_track_reviews=5))
    response = prescription(**UNKNOWN)
    _, meta = run(eng, response)
    tid = meta['template_id']
    for i in range(2, 6):
        run(eng, prescription(name=f'Mr Person {i}', **UNKNOWN), f'job-{i:03d}')
    relearner = Relearner(eng, lambda loc: response)

    correct(eng, 'fb-1', 'job-001')
    out, _ = run(eng, prescription(name='Mr Early', **UNKNOWN), 'job-010')
    assert template_reason(out).endswith('1 feedback(s) so far, 1 with corrections; '
                                         'retraining on the corrections is in progress')
    relearner.retrain_windows()
    out, _ = run(eng, prescription(name='Mr Later', **UNKNOWN), 'job-011')
    assert ', 1 with corrections; retraining completed ' in template_reason(out)
    assert template_reason(out).endswith('template updated to version 2')

    for i in range(2, 6):
        correct(eng, f'fb-{i}', f'job-{i:03d}')
    # Review complete, but the retraining on the last corrections has not run yet.
    out, meta = run(eng, prescription(name='Ms Waiting', **UNKNOWN), 'job-012')
    assert meta['template_status'] == 'provisional' and out['flag_for_review']
    assert template_reason(out) == ('New template: review complete (5 of 5 feedbacks, 5 with corrections); '
                                    'retraining on the corrections is in progress, '
                                    'the template becomes active when it completes')

    [done] = relearner.retrain_windows()
    assert done['promoted_by'] == 'fast_track'
    out, meta = run(eng, prescription(name='Ms Active', **UNKNOWN), 'job-013')
    assert meta['template_status'] == 'active' and meta['template_id'] == tid
    assert not any('template' in r for r in out['review_reason'])


def test_alert_says_when_retraining_failed():
    eng = engine(cfg=replace(CFG, fast_track_reviews=1))
    response = prescription(**UNKNOWN)
    run(eng, response)
    correct(eng, 'fb-1')
    relearner = Relearner(eng, lambda loc: (_ for _ in ()).throw(RuntimeError('Textract unavailable')))
    for _ in range(5):                                   # gives up after 5 attempts
        relearner.retrain_windows()
    out, meta = run(eng, prescription(name='Ms Stuck', **UNKNOWN), 'job-002')
    assert meta['template_status'] == 'provisional'
    assert template_reason(out) == ('New template: review complete (1 of 1 feedbacks, 1 with corrections); '
                                    'retraining on the corrections failed; '
                                    'the template stays under review until it is fixed')


def test_window_ends_after_seven_days_and_keeps_flagging_until_then():
    eng = engine()
    response = prescription(**UNKNOWN)
    _, meta = run(eng, response)
    run(eng, prescription(name='Ms B', **UNKNOWN), 'job-002')
    tid = meta['template_id']
    correct(eng, 'fb-1')
    relearner = Relearner(eng, lambda loc: response)
    eng.housekeeping(remapper=relearner)
    assert eng.latest_version(tid)['status'] == 'provisional'        # day 0: still in review
    age_window(eng, tid, 6)
    assert eng.housekeeping(remapper=relearner)['promoted'] == []
    age_window(eng, tid, 7)
    summary = eng.housekeeping(remapper=relearner)
    assert summary['promoted'] == [{'template_id': tid, 'version': 2, 'promoted_by': 'review_window'}]


def test_corrected_version_of_an_active_template_opens_a_new_window():
    eng = engine()
    response = prescription(**UNKNOWN)
    _, meta = run(eng, response)
    tid = meta['template_id']
    for i in range(20):
        run(eng, prescription(name=f'Mr Person {i}', **UNKNOWN), f'job-{i + 1:03d}')
        approve_as_sent(eng, f'fb-{i}', f'job-{i + 1:03d}')
    assert eng.latest_version(tid)['status'] == 'active'
    run(eng, prescription(name='Mr Later', **UNKNOWN), 'job-100')
    result = correct(eng, 'fb-x', 'job-100')
    assert result['effect'] == 'remap_requested' and result['template_status'] == 'suspect'
    [relearned] = Relearner(eng, lambda loc: response).run_pending()
    assert relearned['status'] == 'relearned' and relearned['new_version'] == 2
    window = eng.window(tid)
    assert window['window_no'] == 2 and window['state'] == 'open' and window['feedback'] == 0
    out, meta2 = run(eng, prescription(name='Ms Next', **UNKNOWN), 'job-101')
    assert meta2['template_version'] == 2
    assert any(r.startswith('Corrected template: ') for r in out['review_reason'])
    assert approve_as_sent(eng, 'fb-y', 'job-101')['effect'] == 'counted'


def test_cached_label_evidence_holds_no_patient_values():
    eng = engine()
    response = prescription(name='Mr John Smith', prisoner='A1234BC', **UNKNOWN)
    run(eng, response)
    correct(eng, 'fb-1')
    Relearner(eng, lambda loc: response).retrain_windows()
    [evidence] = eng.store.scan('EVIDENCE#')
    assert evidence['found']['patient|prisoner_number']['label']['text'] == 'Inmate Ref'
    text = json.dumps(evidence)
    assert 'John Smith' not in text and 'A1234BC' not in text and '19 Dec' not in text
    window = json.dumps(eng.window(evidence['template_id']))
    assert 'John Smith' not in window and 'A1234BC' not in window
def test_export_gives_labelled_examples():
    eng = engine()
    run(eng, prescription(**UNKNOWN))
    approved = copy.deepcopy(eng.get_extraction('job-001')['output'])
    approved['prisoner_number'] = 'A1234BC'
    FeedbackService(eng).submit(feedback('fb-1', record=approved))
    rows = FeedbackService(eng).export(lc.iso(lc.now_utc())[:7])
    assert len(rows) == 1 and rows[0]['approved_output']['prisoner_number'] == 'A1234BC'
    assert rows[0]['ocr_output']['prisoner_number'] == ''
    assert rows[0]['differences'][0]['field'] == 'prisoner_number'
    assert rows[0]['prescription_number'] == '1' and rows[0]['file_name'] == 'job-001.pdf'
    assert rows[0]['extraction_date'] == eng.get_extraction('job-001')['extracted_at']


# --------------------------------------------------------------------------- job result
def test_job_result_carries_extraction_id_and_template(monkeypatch):
    from sigcare_quality import processing
    eng = engine()
    reset_engine(eng)
    try:
        run(eng, prescription(), 'jobx-001')
        details = processing._template_details('jobx', 1)
        assert details['extraction_id'] == 'jobx-001'
        assert details['template']['template_status'] == 'provisional'
    finally:
        reset_engine(None)




# --------------------------------------------------------------------------- Nova Lite request/response
class _Bedrock:
    def __init__(self, text):
        self.text, self.calls = text, []

    def converse(self, **kw):
        self.calls.append(kw)
        return {'output': {'message': {'content': [{'text': self.text}]}}}


def test_nova_request_is_labels_only_and_answer_is_validated():
    from prescription_ocr.templates.fingerprint import compact, label_inventory
    from prescription_ocr.templates.nova import NovaLite
    inv = compact(label_inventory(Document(prescription(**UNKNOWN))))
    ids = {i['text']: i['id'] for i in inv}
    answer = json.dumps({'patient': {'prisoner_number': {'label': ids['Inmate Ref'], 'position': 'right'},
                                     'name': {'label': 'L999'}},                     # unknown id: dropped
                         'tables': {'in_possession_medicines': {'drug_name': ids['Medicine'],
                                                                'dose': ids['Inmate Ref']}}})  # reused id: dropped
    bedrock = _Bedrock('Here you go: ' + answer)
    nova = NovaLite(CFG, client=bedrock)
    out = nova.map_fields(inv, corrected_fields=['prisoner_number'])
    assert out == {'patient': {'prisoner_number': {'label': ids['Inmate Ref'], 'position': 'right'}},
                   'tables': {'in_possession_medicines': {'drug_name': ids['Medicine']}}}
    call = bedrock.calls[0]
    assert call['modelId'] == 'amazon.nova-lite-v1:0' and call['inferenceConfig']['temperature'] == 0
    content = call['messages'][0]['content']
    assert content == [{'text': content[0]['text']}]                    # text only: never an image
    prompt = content[0]['text']
    assert 'Inmate Ref' in prompt and '"prisoner_number"' in prompt
    assert 'A1234BC' not in prompt and 'John Smith' not in prompt and '1990' not in prompt


def test_nova_answer_in_another_shape_is_read_not_crashed():
    # Nova Lite returned a column as {"label": id} instead of the id: "unhashable type: 'dict'".
    from prescription_ocr.templates.fingerprint import compact, label_inventory
    from prescription_ocr.templates.nova import NovaLite
    inv = compact(label_inventory(Document(prescription(**UNKNOWN))))
    ids = {i['text']: i['id'] for i in inv}
    answer = json.dumps({'patient': {'prisoner_number': [ids['Inmate Ref']]},
                         'tables': {'in_possession_medicines': {'drug_name': {'label': ids['Medicine']},
                                                                'dose': {'id': None},
                                                                'route': ['L1', 'L2'],
                                                                'frequency': 5}}})
    out = NovaLite(CFG, client=_Bedrock(answer)).map_fields(inv)
    assert out == {'patient': {'prisoner_number': {'label': ids['Inmate Ref'], 'position': 'right'}},
                   'tables': {'in_possession_medicines': {'drug_name': ids['Medicine']}}}
    assert NovaLite.validate_mapping({'patient': 'x', 'tables': ['y']}, inv) == {'patient': {}, 'tables': {}}


def test_unexpected_nova_failure_still_creates_template():
    class Broken(FakeNova):
        def map_fields(self, *a, **k):
            raise TypeError("unhashable type: 'dict'")
    eng = engine(Broken())
    out, meta = run(eng, prescription(**UNKNOWN))
    assert meta['new_template'] and meta['template_id']
    assert not any('could not run' in r for r in out['review_reason'])
    assert any('Nova Lite unavailable' in r for r in out['review_reason'])
    assert eng.get_template(meta['template_id'], 1)['mapping_source'] == 'rules'


def test_nova_bad_answers_raise_nova_error():
    from prescription_ocr.templates.nova import NovaError, NovaLite
    with pytest.raises(NovaError):
        NovaLite(CFG, client=_Bedrock('no json here')).map_fields([])
    nova = NovaLite(CFG, client=_Bedrock('{"match": "tpl_not_offered", "confidence": 2}'))
    assert nova.confirm_match([], [('tpl_a', [])]) == (None, 1.0)


def test_extract_prescription_pdf_records_the_ledger(tmp_path, monkeypatch):
    from sigcare_quality import textract_integration as ti

    class S3:
        def upload_file(self, *a, **k):
            pass

        def delete_object(self, **k):
            pass

    class OCR:
        def __init__(self, *a, **k):
            pass

        def analyze_s3(self, **k):
            return prescription(**UNKNOWN)

    monkeypatch.setenv('SIGCARE_S3_BUCKET', 'staging-bucket')
    monkeypatch.setattr(ti, '_client', lambda service: S3())
    monkeypatch.setattr(ti, 'TextractOCR', OCR)
    pdf = tmp_path / 'p.pdf'
    pdf.write_bytes(b'%PDF-1.4')
    eng = engine()
    reset_engine(eng)
    try:
        meta = {}
        out = ti.extract_prescription_pdf(pdf, 3, 'jobz', 's3://b/orig.pdf', 's3://b/split/p.pdf', meta=meta)
    finally:
        reset_engine(None)
    assert meta['extraction_id'] == 'jobz-003' and meta['template']['new_template']
    assert out['flag_for_review'] and any(r['value'].startswith('New template') for r in out['review_reason'])
    ledger = eng.get_extraction('jobz-003')
    # Delivered with coordinates; the ledger keeps the plain contract the feedback is compared with.
    from prescription_ocr.coordinates import strip_coordinates
    assert ledger['output'] == strip_coordinates(out) and ledger['prescription_location'] == 's3://b/split/p.pdf'
    assert out['patient_name']['value'] == 'Mr John Smith' and out['patient_name']['coordinates'][0]['page'] == 1


def test_parallel_feedback_in_the_window_is_all_counted(tmp_path):
    from prescription_ocr.templates.crypto import Cipher
    from prescription_ocr.templates.store import EncryptedFileStore
    eng = engine(store=EncryptedFileStore(tmp_path, Cipher(b'0123456789abcdef0123456789abcdef')))
    for i in range(8):
        run(eng, prescription(name=f'Mr Person {i}', **UNKNOWN), f'job-{i:03d}')
    errors = []

    def send(i):
        try:
            (correct if i % 2 else approve_as_sent)(eng, f'fb-{i}', f'job-{i:03d}')
        except Exception as exc:          # pragma: no cover - reported below
            errors.append(exc)
    threads = [threading.Thread(target=send, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    tid = eng.get_extraction('job-000')['template_id']
    window = eng.window(tid)
    assert (window['feedback'], window['approvals'], window['corrections']) == (8, 4, 4)
    assert sorted(m['feedback_id'] for m in window['members']) == sorted(f'fb-{i}' for i in range(8))
    assert window['retrain_requested'] >= 4
