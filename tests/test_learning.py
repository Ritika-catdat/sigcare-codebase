"""Monthly learning run: OCR fixes, handwriting, templates, safety, evaluation gate, trigger."""
import copy
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from prescription_ocr.templates import learning as L
from prescription_ocr.templates.config import TemplateConfig, nova_model_id
from prescription_ocr.templates.feedback import FeedbackService, Relearner
from prescription_ocr.templates.engine import version_sk
from prescription_ocr.templates.store import Update
from template_fixtures import prescription
from test_templates_feedback import CFG, UNKNOWN, engine, feedback, run

LCFG = replace(CFG, relearn_mode='monthly', feedback_enabled=True)


def ex(sent_rows, approved_rows, section='in_possession', template='tpl_a'):
    return {'template_id': template, 'sent': {section: sent_rows}, 'approved': {section: approved_rows}}


def drug(name, dose='1 tablet'):
    return {'drug_name': name, 'dose': dose}


# --------------------------------------------------------------------------- safety
@pytest.mark.parametrize('wrong, right, safe', [
    ('Sertra1ine', 'Sertraline', True), ('5Omg', '50mg', True), ('Paracetarnol', 'Paracetamol', True),
    ('500mg', '50mg', False), ('50mg', '500mg', False), ('10mg', '15mg', False), ('2', '7', False),
])
def test_fixes_never_change_digits(wrong, right, safe):
    assert L.digits_safe(wrong, right) is safe


def test_identity_prescriber_and_notes_are_never_changed():
    model = {'ocr_rules': [{'id': 'r', 'section': 'in_possession', 'field': f, 'wrong': 'Smiht', 'right': 'Smith'}
                           for f in ('drug_name', 'prescriber_name', 'medication_notes')]}
    record = {'patient_name': 'Mr John Smiht', 'in_possession': [
        {'drug_name': 'Smiht', 'prescriber_name': 'Dr Smiht', 'medication_notes': 'see Smiht'}]}
    out, changes = L.apply_model(record, None, model)
    assert out['patient_name'] == 'Mr John Smiht'
    assert out['in_possession'][0] == {'drug_name': 'Smith', 'prescriber_name': 'Dr Smiht',
                                       'medication_notes': 'see Smiht'}
    assert [c['field'] for c in changes] == ['drug_name']


# --------------------------------------------------------------------------- OCR rules
def test_repeated_ocr_fix_becomes_a_rule_and_is_applied():
    examples = [ex([drug('Sertra1ine 50mg tablets')], [drug('Sertraline 50mg tablets')]) for _ in range(4)]
    model = L.learn(examples, CFG, '2026-11')
    assert [(r['wrong'], r['right']) for r in model['ocr_rules']] == [('Sertra1ine', 'Sertraline')]
    out, changes = L.apply_model({'in_possession': [drug('Sertra1ine 100mg tablets')]}, None, model)
    assert out['in_possession'][0]['drug_name'] == 'Sertraline 100mg tablets'
    assert changes[0]['rules'] == ['ocr:in_possession.drug_name:Sertra1ine']


def test_digit_changes_and_inconsistent_fixes_are_not_learned():
    digit = [ex([drug('X', '500mg')], [drug('X', '50mg')]) for _ in range(5)]
    assert L.learn(digit, CFG, 'm')['ocr_rules'] == []
    mixed = [ex([drug('Ca1pol')], [drug('Calpol')]) for _ in range(3)] + \
            [ex([drug('Ca1pol')], [drug('Ca1pol')]) for _ in range(2)]                 # 3 of 5 = 60%
    assert L.learn(mixed, CFG, 'm')['ocr_rules'] == []
    too_few = [ex([drug('Ca1pol')], [drug('Calpol')]) for _ in range(2)]
    assert L.learn(too_few, CFG, 'm')['ocr_rules'] == []


def test_vocabulary_snaps_only_with_identical_digits():
    approved = [ex([drug('Sertraline 50mg tablets')], [drug('Sertraline 50mg tablets')]) for _ in range(3)]
    model = L.learn(approved, CFG, 'm')
    assert model['vocabulary'] == {'in_possession.drug_name': ['Sertraline 50mg tablets']}
    assert L.apply_value('Sertraiine 50mg tablets', 'in_possession', 'drug_name', None, model) == \
        'Sertraline 50mg tablets'
    assert L.apply_value('Sertraline 100mg tablets', 'in_possession', 'drug_name', None, model) == \
        'Sertraline 100mg tablets'


# --------------------------------------------------------------------------- handwriting
def test_handwriting_policy_is_learned_per_template():
    rows = [ex([{'days_duration': '28 day(s) [handwritten: 7]'}], [{'days_duration': '7'}]) for _ in range(3)]
    model = L.learn(rows, CFG, 'm')
    scopes = {(p['scope'], p['policy']) for p in model['handwriting_policies']}
    assert scopes == {('tpl_a', 'use_handwritten'), ('*', 'use_handwritten')}
    value = '14 day(s) [handwritten: 5]'
    assert L.apply_value(value, 'in_possession', 'days_duration', 'tpl_a', model) == '5'


def test_keep_both_and_handwritten_word_fixes():
    both = [ex([{'dose': '1 tablet [handwritten: twice]'}], [{'dose': '1 tablet twice'}]) for _ in range(3)]
    model = L.learn(both, CFG, 'm')
    assert {p['policy'] for p in model['handwriting_policies']} == {'use_both'}
    misread = [ex([{'dose': '1 tablet [handwritten: Iwice]'}], [{'dose': '1 tablet twice'}]) for _ in range(3)]
    model = L.learn(misread, CFG, 'm')
    assert [(r['wrong'], r['right']) for r in model['handwriting_rules']] == [('Iwice', 'twice')]


def test_no_policy_keeps_the_handwriting_marker():
    assert L.apply_value('1 tablet [handwritten: 2]', 'in_possession', 'dose', None, {'ocr_rules': []}) == \
        '1 tablet [handwritten: 2]'


# --------------------------------------------------------------------------- evaluation gate
def test_rule_that_breaks_an_approved_value_is_dropped():
    examples = [ex([drug('Ca1pol')], [drug('Calpol')]) for _ in range(3)] + [ex([drug('Ca1pol')], [drug('Ca1pol')])]
    loose = replace(CFG, learning_min_consistency=.5)
    model = L.learn(examples, loose, 'm')
    assert model['ocr_rules']
    filtered, dropped = L.filter_harmful(model, examples)
    assert filtered['ocr_rules'] == [] and dropped == ['ocr:in_possession.drug_name:Ca1pol']


def test_new_rules_deploy_only_when_they_do_at_least_as_well():
    good = [ex([drug('Sertra1ine 50mg')], [drug('Sertraline 50mg')]) for _ in range(10)]
    model, report = L.train_and_select(good, None, CFG, '2026-11')
    assert report['decision'] == 'deployed new rules' and model['ocr_rules']
    assert report['test_correct']['new_rules'] > report['test_correct']['no_rules']
    # newest feedback contradicts the old habit: the new rules would make things worse
    shifted = good[:8] + [ex([drug('Sertra1ine 50mg')], [drug('Sertra1ine 50mg')]) for _ in range(3)]
    model, report = L.train_and_select(shifted, None, replace(CFG, learning_holdout=.25), '2026-11')
    assert model is None and report['decision'].startswith('kept current rules')
    model, report = L.train_and_select(good[:3], None, CFG, '2026-11')
    assert model is None and 'not enough feedback' in report['decision']


# --------------------------------------------------------------------------- end to end
def _collect(eng, n, misread='Sertra1ine 50mg tablets', right='Sertraline 50mg tablets'):
    for i in range(n):
        out, _ = run(eng, prescription(name=f'Mr Patient {chr(65 + i)}', drugs=((misread, '1 daily'),)), f'job-{i:03d}')
        fixed = copy.deepcopy(out)
        fixed['in_possession'][0]['drug_name'] = right
        result = FeedbackService(eng).submit(feedback(f'fb-{i}', f'job-{i:03d}', fixed))
        assert result['outcome'] == 'approved_with_other_corrections' and result['effect'] == 'counted'


def test_month_end_run_learns_and_the_next_extraction_uses_it():
    eng = engine(cfg=LCFG)
    _collect(eng, 8)
    report = L.run_learning(eng, month='2026-11')
    assert report['decision'] == 'deployed new rules'
    out, meta = run(eng, prescription(name='Ms New Patient', drugs=(('Sertra1ine 50mg tablets', '1 daily'),)), 'job-100')
    assert out['in_possession'][0]['drug_name'] == 'Sertraline 50mg tablets'
    ledger = eng.get_extraction('job-100')
    assert ledger['raw_output']['in_possession'][0]['drug_name'] == 'Sertra1ine 50mg tablets'
    assert ledger['learned_changes'][0]['field'] == 'drug_name'
    # the model and the report hold no personal data
    stored = json.dumps(eng.store.get(L.MODEL_PK, L.MODEL_SK)) + json.dumps(eng.store.get('REPORT#2026-11', 'REPORT'))
    for value in ('Patient', 'John', 'A1234BC', '19 Dec 1990'):
        assert value not in stored


def test_learning_runs_automatically_on_the_last_day_of_the_month():
    eng = engine(cfg=LCFG)
    store = eng.store
    store.put({'pk': L.RUN_PK, 'sk': '2026-10', 'status': 'done'})
    at = lambda d, h: datetime(2026, 11, d, h, 30, tzinfo=timezone.utc)   # GMT in November
    assert L.due_months(at(29, 23), LCFG, store) == []
    assert L.due_months(at(30, 21), LCFG, store) == []
    assert L.due_months(at(30, 22), LCFG, store) == ['2026-11']
    _collect(eng, 8)
    summary = eng.housekeeping(now=at(30, 22))
    assert summary['learning']['decision'] == 'deployed new rules'
    assert store.get(L.RUN_PK, '2026-11')['status'] == 'done'
    assert eng.housekeeping(now=at(30, 23))['learning'] is None            # once per month
    # a missed month-end is caught up next month
    december = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    store.update(L.Update(L.RUN_PK, '2026-11', set={'status': 'failed', 'attempts': 1}))
    assert L.due_months(december, LCFG, store) == ['2026-11']


def test_feedback_loop_switch_turns_learning_off():
    eng = engine(cfg=replace(LCFG, feedback_enabled=False))
    _collect(eng, 8)
    assert eng.housekeeping(now=datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc))['learning'] is None
    assert eng.store.get(L.MODEL_PK, L.MODEL_SK) is None


def test_applying_learned_rules_can_be_switched_off():
    eng = engine(cfg=LCFG)
    _collect(eng, 8)
    L.run_learning(eng, month='2026-11')
    eng.cfg = replace(eng.cfg, apply_learned_rules=False)
    out, _ = run(eng, prescription(drugs=(('Sertra1ine 50mg tablets', '1 daily'),)), 'job-200')
    assert out['in_possession'][0]['drug_name'] == 'Sertra1ine 50mg tablets'


def test_feedback_switch_off_stops_rules_learned_earlier():
    eng = engine(cfg=LCFG)
    _collect(eng, 8)
    L.run_learning(eng, month='2026-11')
    out, _ = run(eng, prescription(drugs=(('Sertra1ine 50mg tablets', '1 daily'),)), 'job-200')
    assert out['in_possession'][0]['drug_name'] == 'Sertraline 50mg tablets'      # rules in use
    eng.cfg = replace(eng.cfg, feedback_enabled=False)
    out, _ = run(eng, prescription(drugs=(('Sertra1ine 50mg tablets', '1 daily'),)), 'job-201')
    assert out['in_possession'][0]['drug_name'] == 'Sertra1ine 50mg tablets'      # loop off: none used


def test_month_end_run_relearns_templates_from_several_documents():
    eng = engine(cfg=LCFG)
    eng.store.put({'pk': L.RUN_PK, 'sk': '2026-10', 'status': 'done'})      # October already learned
    # An active template (past its review window): corrections are queued for the month-end run.
    _, seed = run(eng, prescription(**UNKNOWN), 'job-099')
    eng.store.update(Update(f"TEMPLATE#{seed['template_id']}", version_sk(1),
                            set={'status': 'active', 'gsi1pk': 'STATUS#active'}))
    eng.store.update(Update(f"WINDOW#{seed['template_id']}", 'WINDOW', set={'state': 'closed'}))
    eng.invalidate()
    responses = {}
    for i in range(3):
        response = prescription(name=f'Mr Person {chr(65 + i)}', prisoner=f'A12{i}4BC', **UNKNOWN)
        out, meta = run(eng, response, f'job-{i:03d}')
        responses[f's3://b/split/job-{i:03d}.pdf'] = response
        fixed = copy.deepcopy(out)
        fixed['prisoner_number'] = f'A12{i}4BC'
        FeedbackService(eng).submit(feedback(f'fb-{i}', f'job-{i:03d}', fixed))
    assert eng.housekeeping(now=datetime(2026, 11, 10, 12, tzinfo=timezone.utc),
                            remapper=Relearner(eng, responses.__getitem__))['relearned'] == []   # monthly mode
    report = L.run_learning(eng, Relearner(eng, responses.__getitem__), month='2026-11')
    assert report['templates_relearned'] == 1
    v2 = eng.get_template(meta['template_id'], 2)
    assert v2['patient_aliases']['prisoner_number'] == ['Inmate Ref']
    assert v2['evidence_documents'] == 1 and v2['learned'][0]['agreement'] == '1/1'


def test_relearning_votes_across_documents():
    eng = engine(cfg=LCFG)
    responses = {}
    for i in range(3):
        response = prescription(name=f'Mr Person {chr(65 + i)}', prisoner=f'A12{i}4BC', **UNKNOWN)
        out, meta = run(eng, response, f'job-{i:03d}')
        responses[f's3://b/split/job-{i:03d}.pdf'] = response
    tid = meta['template_id']
    # three corrections queued against the same version (as if received before relearning ran)
    for i in range(3):
        out = eng.get_extraction(f'job-{i:03d}')['output']
        fixed = copy.deepcopy(out)
        fixed['prisoner_number'] = f'A12{i}4BC'
        document = f'feedback/2026/Nov/0{i + 1}/job-{i:03d}-fb{i}.json.enc'
        eng.store.put_document(document, {'feedback_id': f'fb-{i}', 'differences': [
            {'section': 'patient', 'field': 'prisoner_number', 'row': None, 'sent': '',
             'approved': f'A12{i}4BC', 'kind': 'added', 'category': 'mapping'}]})
        eng.store.put({'pk': f'FEEDBACK#fb-{i}', 'sk': 'FEEDBACK', 'feedback_id': f'fb-{i}', 'document': document})
        eng.store.put({'pk': f'REMAP#fb-{i}', 'sk': 'QUEUE', 'gsi1pk': 'REMAP#PENDING', 'gsi1sk': f'2026-11-0{i + 1}',
                       'feedback_id': f'fb-{i}', 'template_id': tid, 'template_version': 1,
                       'extraction_id': f'job-{i:03d}', 'prescription_location': f's3://b/split/job-{i:03d}.pdf',
                       'queued_at': f'2026-11-0{i + 1}T00:00:00Z'})
    results = Relearner(eng, responses.__getitem__).run_pending()
    assert len(results) == 1 and results[0]['documents'] == 3
    v2 = eng.get_template(tid, 2)
    assert v2['learned'][0]['agreement'] == '3/3' and len(v2['learned_from_feedback']) == 3
    assert eng.store.query_gsi1('REMAP#PENDING') == []


# --------------------------------------------------------------------------- Nova Lite / Pro
def test_nova_model_switch(monkeypatch):
    assert nova_model_id('lite') == 'amazon.nova-lite-v1:0'
    assert nova_model_id('pro') == 'amazon.nova-pro-v1:0'
    assert nova_model_id('pro', 'some.other-model') == 'some.other-model'
    with pytest.raises(ValueError):
        nova_model_id('premier')
    monkeypatch.setenv('SIGCARE_NOVA_MODEL', 'pro')
    monkeypatch.delenv('SIGCARE_NOVA_MODEL_ID', raising=False)
    monkeypatch.delenv('BEDROCK_MODEL_ID', raising=False)
    assert TemplateConfig.from_env().nova_model_id == 'amazon.nova-pro-v1:0'


def test_cli_learn_model_and_report(capsys):
    from prescription_ocr.templates import cli, reset_engine
    eng = engine(cfg=LCFG)
    _collect(eng, 8)
    reset_engine(eng)
    try:
        assert cli.main(['learn', '--month', '2026-11', '--dry-run']) == 0
        assert '"dry_run": true' in capsys.readouterr().out
        assert eng.store.get(L.MODEL_PK, L.MODEL_SK) is None                # dry run changes nothing
        assert cli.main(['learn', '--month', '2026-11']) == 0
        assert cli.main(['model']) == 0
        out = capsys.readouterr().out
        assert '"ocr_rules": 1' in out
        assert cli.main(['report', '--month', '2026-11']) == 0
        assert 'deployed new rules' in capsys.readouterr().out
    finally:
        reset_engine(None)
