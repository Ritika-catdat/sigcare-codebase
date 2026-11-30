"""Monthly learning run: learns from all collected feedback (approved records).

Runs automatically on the last day of each month (after SIGCARE_LEARNING_RUN_HOUR,
Europe/London), from the S3 worker's hourly housekeeping, when the feedback loop is
on (SIGCARE_FEEDBACK_ENABLED=true). A month whose run was missed (worker down) is
caught up the next time housekeeping runs. Manual run: `sigcare-templates learn`.

What it learns
  1. Reading templates: corrected templates are relearned from the approved values,
     several documents per template voting on each label (feedback.Relearner).
  2. Reading text (OCR): word-level fixes the users keep making in medication and
     allergy fields ("Sertra1ine" -> "Sertraline", "5Omg" -> "50mg"), and a vocabulary
     of approved drug / allergy names.
  3. Reading handwriting: how users resolve a printed value with a handwritten change
     ("28 days [handwritten: 7]" -> "7": use the handwritten part, the printed part, or
     both), per template and field, and word-level fixes for misread handwritten words.

How a rule set is accepted (the reward is agreement with what users approved)
  * rules are learned from the older feedback and scored on the newest
    SIGCARE_LEARNING_HOLDOUT share, which they have not seen;
  * the new rules are used only if they match at least as many approved values as both
    "no rules" and the current rules, and break none;
  * any single rule that turns a value users had approved as correct into a wrong one
    is dropped;
  * the rules are then re-learned from all feedback with the same filter and saved.

Safety: rules never touch patient identity fields, prescriber names or free-text notes;
a fix may only change look-alike characters next to digits (O/0, l/1, S/5, ...) and
never adds, removes or changes a digit (so "500mg" can never become "50mg"); a drug name
is snapped to the vocabulary only when its digits are identical. Learned rules are
applied after extraction and never clear a review flag.

Nothing personal is stored in the model: it holds medication/allergy words, counts and
template ids. Reports hold counts only.
"""
from __future__ import annotations

import calendar
import copy
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

from . import lifecycle as lc
from .feedback import SECTIONS, _align, feedback_documents
from .fingerprint import SALUTATIONS
from .store import ConditionFailed, Update

LOG = logging.getLogger(__name__)

# Fields rules may change. Never: patient identity, prescriber/issuer names, notes.
LEARNABLE = {
    'in_possession': ('drug_name', 'dose', 'medication_type', 'quantity', 'days_duration',
                      'possession_quantity', 'possession_interval', 'start_date'),
    'not_in_possession': ('drug_name', 'dose', 'administration_dose_time_description', 'quantity',
                          'days_duration', 'start_date', 'end_date'),
    'allergy': ('allergy_or_sensitivity', 'start_date', 'end_date'),
}
VOCABULARY_FIELDS = {('in_possession', 'drug_name'), ('not_in_possession', 'drug_name'),
                     ('allergy', 'allergy_or_sensitivity')}
HANDWRITTEN = re.compile(r'\s*\[handwritten:\s*([^\]]*)\]', re.IGNORECASE)
LOOKALIKES = {frozenset(p) for p in ('0O', '0o', '0D', '1l', '1I', '1i', '1|', '5S', '5s', '8B', '2Z', '6G', '9g')}
MODEL_PK, MODEL_SK = 'MODEL#current', 'MODEL'
RUN_PK = 'LEARNING#RUN'
MAX_RUN_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _n(value) -> str:
    return ' '.join(str(value if value is not None else '').split()).casefold()


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def split_handwriting(value) -> tuple[str, str | None]:
    """'28 day(s) [handwritten: 7]' -> ('28 day(s)', '7')."""
    text = str(value or '')
    match = HANDWRITTEN.search(text)
    if not match:
        return text.strip(), None
    return (text[:match.start()] + text[match.end():]).strip(), match.group(1).strip()


def digits_safe(wrong: str, right: str) -> bool:
    """A fix may change look-alike characters, never a digit's value or count."""
    if re.sub(r'\D', '', wrong) == re.sub(r'\D', '', right):
        return True
    if len(wrong) != len(right):
        return False
    return all(a == b or frozenset((a, b)) in LOOKALIKES for a, b in zip(wrong, right))


def _token_pairs(sent: str, approved: str) -> list[tuple[str, str]]:
    a, b = sent.split(), approved.split()
    pairs = []
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == 'replace' and i2 - i1 == j2 - j1:
            pairs += [(x, y) for x, y in zip(a[i1:i2], b[j1:j2]) if x != y and _ratio(x.lower(), y.lower()) >= .5]
    return pairs


def _valid_token_rule(wrong: str, right: str) -> bool:
    return (wrong != right and digits_safe(wrong, right)
            and wrong.rstrip('.').casefold() not in SALUTATIONS and right.rstrip('.').casefold() not in SALUTATIONS)


# ---------------------------------------------------------------------------
# Examples from feedback
# ---------------------------------------------------------------------------
def examples_from_feedback(documents: list[dict]) -> list[dict]:
    """(template, raw OCR output, approved output) per stored feedback file, oldest first."""
    out = []
    for doc in sorted(documents, key=lambda d: str(d.get('received_at', ''))):
        sent = doc.get('ocr_output_raw') or doc.get('ocr_output')
        approved = doc.get('approved_output')
        if not isinstance(sent, dict) or not isinstance(approved, dict):
            continue
        out.append({'template_id': (doc.get('template') or {}).get('template_id'), 'sent': sent,
                    'approved': approved, 'received_at': doc.get('received_at')})
    return out


def _field_pairs(example: dict):
    """(section, field, sent value, approved value) for every learnable field present in both."""
    for section, (_kind, _fields, key) in SECTIONS.items():
        if section not in LEARNABLE or not isinstance(example['approved'].get(section), list):
            continue
        sent_rows = [r for r in example['sent'].get(section) or [] if isinstance(r, dict)]
        approved_rows = [r for r in example['approved'][section] if isinstance(r, dict)]
        pairs, _, _ = _align(sent_rows, approved_rows, key)
        for si, ai in pairs:
            for fld in LEARNABLE[section]:
                if fld in approved_rows[ai] and fld in sent_rows[si]:
                    yield section, fld, str(sent_rows[si].get(fld) or ''), str(approved_rows[ai].get(fld) or '')


# ---------------------------------------------------------------------------
# Learning
# ---------------------------------------------------------------------------
def learn(examples: list[dict], cfg, month: str) -> dict:
    """Learn a rule set from examples (no filtering yet)."""
    occurrences = Counter()                      # (section, field, token) seen in printed sent text
    corrections = defaultdict(Counter)           # (section, field, wrong) -> right -> count
    hw_occurrences, hw_corrections = Counter(), defaultdict(Counter)
    policy_obs = defaultdict(Counter)            # (template|'*', section, field) -> policy -> count
    vocab = defaultdict(Counter)                 # (section, field) -> approved value -> count

    for ex in examples:
        for section, fld, sent, approved in _field_pairs(ex):
            printed, handwritten = split_handwriting(sent)
            if (section, fld) in VOCABULARY_FIELDS and approved.strip():
                vocab[(section, fld)][' '.join(approved.split())] += 1
            if handwritten is not None:
                if _n(approved) == _n(handwritten):
                    policy = 'use_handwritten'
                elif _n(approved) == _n(printed):
                    policy = 'use_printed'
                elif _n(approved) == _n(f'{printed} {handwritten}'):
                    policy = 'use_both'
                else:
                    policy = 'other'
                for scope in {ex['template_id'] or '*', '*'}:
                    policy_obs[(scope, section, fld)][policy] += 1
                hw_tokens = handwritten.split()
                for token in hw_tokens:
                    hw_occurrences[token] += 1
                # Misread handwritten words: compare with the approved value, as written by hand
                # alone or after the printed text.
                for candidate in (handwritten, f'{printed} {handwritten}'.strip()):
                    if _ratio(_n(approved), _n(candidate)) >= .5:
                        for wrong, right in _token_pairs(candidate, approved):
                            if wrong in hw_tokens:
                                hw_corrections[wrong][right] += 1
                        break
                continue
            for token in printed.split():
                occurrences[(section, fld, token)] += 1
            if _n(printed) != _n(approved) and _ratio(_n(printed), _n(approved)) >= cfg.ocr_similarity:
                for wrong, right in _token_pairs(printed, approved):
                    corrections[(section, fld, wrong)][right] += 1

    def accept(counter: Counter, seen: int) -> tuple[str, int] | None:
        right, support = counter.most_common(1)[0]
        if support >= cfg.learning_min_support and seen and support / seen >= cfg.learning_min_consistency:
            return right, support
        return None

    ocr_rules = []
    for (section, fld, wrong), counter in corrections.items():
        hit = accept(counter, occurrences[(section, fld, wrong)])
        if hit and _valid_token_rule(wrong, hit[0]):
            ocr_rules.append({'id': f'ocr:{section}.{fld}:{wrong}', 'section': section, 'field': fld,
                              'wrong': wrong, 'right': hit[0], 'support': hit[1]})
    hw_rules = []
    for wrong, counter in hw_corrections.items():
        hit = accept(counter, hw_occurrences[wrong])
        if hit and _valid_token_rule(wrong, hit[0]):
            hw_rules.append({'id': f'hw:{wrong}', 'wrong': wrong, 'right': hit[0], 'support': hit[1]})
    policies = []
    for (scope, section, fld), counter in policy_obs.items():
        policy, support = counter.most_common(1)[0]
        total = sum(counter.values())
        if policy != 'other' and support >= cfg.learning_min_support and support / total >= cfg.learning_min_consistency:
            policies.append({'id': f'policy:{scope}:{section}.{fld}', 'scope': scope, 'section': section,
                             'field': fld, 'policy': policy, 'support': support})
    vocabulary = {f'{section}.{fld}': sorted(v for v, c in counter.items() if c >= cfg.learning_min_support)
                  for (section, fld), counter in vocab.items()}
    return {'version': month, 'created_at': lc.iso(lc.now_utc()), 'trained_on': len(examples),
            'ocr_rules': sorted(ocr_rules, key=lambda r: r['id']), 'handwriting_rules': sorted(hw_rules, key=lambda r: r['id']),
            'handwriting_policies': sorted(policies, key=lambda r: r['id']),
            'vocabulary': {k: v for k, v in vocabulary.items() if v}}


# ---------------------------------------------------------------------------
# Applying rules
# ---------------------------------------------------------------------------
def _snap(value: str, vocabulary: list[str]) -> str | None:
    if not vocabulary or _n(value) in {_n(v) for v in vocabulary}:
        return None
    scored = sorted(((_ratio(_n(value), _n(v)), v) for v in vocabulary), reverse=True)
    best_score, best = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= .92 and best_score - runner_up >= .03 and re.sub(r'\D', '', value) == re.sub(r'\D', '', best):
        return best
    return None


def apply_value(value: str, section: str, fld: str, template_id: str | None, model: dict,
                applied: list | None = None) -> str:
    """One field's value with the learned rules applied."""
    applied = applied if applied is not None else []
    printed, handwritten = split_handwriting(value)
    if handwritten is not None:
        hw = {r['wrong']: r for r in model.get('handwriting_rules', [])}
        tokens = []
        for token in handwritten.split():
            if token in hw:
                applied.append(hw[token]['id'])
                token = hw[token]['right']
            tokens.append(token)
        handwritten = ' '.join(tokens)
        policies = {(p['scope'], p['section'], p['field']): p for p in model.get('handwriting_policies', [])}
        policy = policies.get((template_id, section, fld)) or policies.get(('*', section, fld))
        if policy and policy['policy'] == 'use_handwritten' and handwritten:
            applied.append(policy['id'])
            return handwritten
        if policy and policy['policy'] == 'use_printed' and printed:
            applied.append(policy['id'])
            return printed
        if policy and policy['policy'] == 'use_both' and printed and handwritten:
            applied.append(policy['id'])
            return f'{printed} {handwritten}'
        # No learned policy: keep the marker so the reviewer still sees both parts.
        return f'{printed} [handwritten: {handwritten}]' if printed else value
    rules = {(r['section'], r['field'], r['wrong']): r for r in model.get('ocr_rules', [])}
    tokens, changed = [], False
    for token in printed.split():
        rule = rules.get((section, fld, token))
        if rule:
            applied.append(rule['id'])
            token, changed = rule['right'], True
        tokens.append(token)
    result = ' '.join(tokens) if changed else value
    if (section, fld) in VOCABULARY_FIELDS:
        snapped = _snap(result, model.get('vocabulary', {}).get(f'{section}.{fld}', []))
        if snapped:
            applied.append(f'vocab:{section}.{fld}')
            result = snapped
    return result


def apply_model(record: dict, template_id: str | None, model: dict | None) -> tuple[dict, list[dict]]:
    """The record with learned rules applied, and what was changed (field and rule ids only)."""
    if not model:
        return record, []
    out, changes = copy.deepcopy(record), []
    for section, fields in LEARNABLE.items():
        for index, row in enumerate(out.get(section) or []):
            if not isinstance(row, dict):
                continue
            for fld in fields:
                if not row.get(fld):
                    continue
                applied: list = []
                new = apply_value(str(row[fld]), section, fld, template_id, model, applied)
                if applied and new != row[fld]:
                    row[fld] = new
                    changes.append({'section': section, 'row': index, 'field': fld, 'rules': applied})
    return out, changes


# ---------------------------------------------------------------------------
# Scoring and selection
# ---------------------------------------------------------------------------
def score(examples: list[dict], model: dict | None) -> dict:
    """How many approved learnable values the (rule-applied) sent values match."""
    correct = total = broken = fixed = 0
    blamed = Counter()
    for ex in examples:
        for section, fld, sent, approved in _field_pairs(ex):
            applied: list = []
            new = apply_value(sent, section, fld, ex['template_id'], model, applied) if model else sent
            was_ok, now_ok = _n(sent) == _n(approved), _n(new) == _n(approved)
            total += 1
            correct += now_ok
            if was_ok and not now_ok:
                broken += 1
                blamed.update(applied)
            if not was_ok and now_ok:
                fixed += 1
    return {'correct': correct, 'total': total, 'fixed': fixed, 'broken': broken, 'blamed': dict(blamed)}


def _without(model: dict, rule_ids: set[str]) -> dict:
    out = dict(model)
    for key in ('ocr_rules', 'handwriting_rules', 'handwriting_policies'):
        out[key] = [r for r in model.get(key, []) if r['id'] not in rule_ids]
    if any(r.startswith('vocab:') for r in rule_ids):
        out['vocabulary'] = {k: v for k, v in model.get('vocabulary', {}).items() if f'vocab:{k}' not in rule_ids}
    return out


def filter_harmful(model: dict, examples: list[dict]) -> tuple[dict, list[str]]:
    """Drop every rule that turns an approved-correct value into a wrong one."""
    dropped: list[str] = []
    for _ in range(5):
        result = score(examples, model)
        if not result['blamed']:
            break
        dropped += list(result['blamed'])
        model = _without(model, set(result['blamed']))
    return model, sorted(set(dropped))


def rule_count(model: dict | None) -> int:
    if not model:
        return 0
    return (len(model.get('ocr_rules', [])) + len(model.get('handwriting_rules', []))
            + len(model.get('handwriting_policies', [])) + sum(len(v) for v in model.get('vocabulary', {}).values()))


def train_and_select(examples: list[dict], current: dict | None, cfg, month: str) -> tuple[dict | None, dict]:
    """Learn, test on held-back newest feedback, and decide whether to deploy."""
    report: dict = {'feedback_examples': len(examples)}
    if len(examples) < max(2 * cfg.learning_min_support, 5):
        report['decision'] = 'kept current rules: not enough feedback yet'
        return None, report
    split = max(1, int(round(len(examples) * cfg.learning_holdout)))
    train, test = examples[:-split], examples[-split:]
    candidate, dropped = filter_harmful(learn(train, cfg, month), train)
    base, now, cand = score(test, None), score(test, current), score(test, candidate)
    report.update({'train': len(train), 'test': len(test), 'dropped_harmful_rules': len(dropped),
                   'test_correct': {'no_rules': base['correct'], 'current_rules': now['correct'],
                                    'new_rules': cand['correct'], 'of': base['total']},
                   'new_rules_broken_on_test': cand['broken']})
    if cand['broken'] or cand['correct'] < max(base['correct'], now['correct']):
        report['decision'] = 'kept current rules: new rules did not do at least as well on held-back feedback'
        return None, report
    final, dropped_all = filter_harmful(learn(examples, cfg, month), examples)
    final_score = score(examples, final)
    final['evaluation'] = {'all_feedback': {k: final_score[k] for k in ('correct', 'total', 'fixed', 'broken')},
                           'held_back_test': report['test_correct']}
    report.update({'decision': 'deployed new rules', 'rules': rule_count(final),
                   'previous_rules': rule_count(current), 'dropped_harmful_rules_final': len(dropped_all)})
    return final, report


# ---------------------------------------------------------------------------
# The monthly run
# ---------------------------------------------------------------------------
def load_model(store) -> dict | None:
    item = store.get(MODEL_PK, MODEL_SK)
    return json.loads(item['model_json']) if item else None


def run_learning(engine, relearner=None, month: str | None = None, dry_run: bool = False) -> dict:
    """One learning run over all collected feedback."""
    cfg, store = engine.cfg, engine.store
    month = month or lc.now_utc().strftime('%Y-%m')
    templates = relearner.run_pending(limit=10_000) if (relearner and not dry_run) else []
    examples = examples_from_feedback(feedback_documents(store))
    current = load_model(store)
    model, report = train_and_select(examples, current, cfg, month)
    report.update({'month': month, 'run_at': lc.iso(lc.now_utc()), 'dry_run': dry_run,
                   'templates_relearned': sum(r.get('status') == 'relearned' for r in templates),
                   'template_relearning_failed': sum(r.get('status') in ('failed', 'retry') for r in templates)})
    if model and not dry_run:
        body = json.dumps(model, ensure_ascii=False)
        store.put({'pk': f'MODEL#{month}', 'sk': MODEL_SK, 'model_json': body})
        store.put({'pk': MODEL_PK, 'sk': MODEL_SK, 'model_json': body, 'version': month})
        engine.invalidate_model()
    if not dry_run:
        store.put({'pk': f'REPORT#{month}', 'sk': 'REPORT', 'report_json': json.dumps(report)})
    LOG.info('Learning run %s: %s', month, report.get('decision'))
    return report


def due_months(now: datetime, cfg, store) -> list[str]:
    """Months whose run is due: this month on its last day after the run hour, and a missed previous month."""
    local = now.astimezone(ZoneInfo(cfg.learning_timezone))
    due = []
    previous = (local.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
    if not _finished(store.get(RUN_PK, previous)):
        due.append(previous)
    if local.day == calendar.monthrange(local.year, local.month)[1] and local.hour >= cfg.learning_run_hour:
        current = local.strftime('%Y-%m')
        if not _finished(store.get(RUN_PK, current)):
            due.append(current)
    return due


def _finished(run: dict | None) -> bool:
    if not run:
        return False
    if run.get('status') == 'done':
        return True
    if run.get('status') == 'failed':
        return int(run.get('attempts') or 0) >= MAX_RUN_ATTEMPTS
    if run.get('status') == 'running':                    # a crashed run is retried after 6 hours
        return lc.now_utc() - lc.parse_iso(run['started_at']) < timedelta(hours=6)
    return False


def _claim(store, month: str) -> bool:
    when = lc.iso(lc.now_utc())
    try:
        store.put({'pk': RUN_PK, 'sk': month, 'status': 'running', 'started_at': when, 'attempts': 1},
                  if_absent=True)
        return True
    except ConditionFailed:
        run = store.get(RUN_PK, month) or {}
        if _finished(run):
            return False
        try:
            store.update(Update(RUN_PK, month, expect={'status': run.get('status')},
                                set={'status': 'running', 'started_at': when}, add={'attempts': 1}))
            return True
        except ConditionFailed:
            return False


def maybe_run(engine, relearner, now: datetime | None = None) -> dict | None:
    """Called by hourly housekeeping: run the month-end learning when it is due."""
    now = now or lc.now_utc()
    months = due_months(now, engine.cfg, engine.store)
    if not months:
        return None
    month = months[-1]                                    # one run covers all feedback collected so far
    claimed = [m for m in months if _claim(engine.store, m)]
    if month not in claimed:
        return None
    try:
        report = run_learning(engine, relearner, month)
        for m in claimed:
            engine.store.update(Update(RUN_PK, m, set={'status': 'done', 'finished_at': lc.iso(lc.now_utc()),
                                                       'decision': report.get('decision'),
                                                       'covered_by': month}))
        return report
    except Exception as exc:
        LOG.exception('Learning run %s failed', month)
        for m in claimed:
            engine.store.update(Update(RUN_PK, m, set={'status': 'failed',
                                                       'error': f'{type(exc).__name__}: {exc}'[:300]}))
        return {'month': month, 'decision': f'failed: {type(exc).__name__}'}
