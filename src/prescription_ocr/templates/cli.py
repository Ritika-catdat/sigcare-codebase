"""sigcare-templates: manage the template repository and submit feedback by hand.

  sigcare-templates list [--status provisional]
  sigcare-templates show tpl_ab12cd34ef56 [--version 2]
  sigcare-templates housekeeping                 retrain, promote, alert, relearn queued corrections
  sigcare-templates retrain                      retrain new templates from their review-window feedback now
  sigcare-templates feedback submit approved.json [--url https://.../api/v1/feedback]
  sigcare-templates feedback approve --extraction-id <job>-001 --by jsmith [--url ...]
  sigcare-templates feedback export --month 2026-11 --out feedback-2026-11.jsonl.enc
  sigcare-templates feedback export --date 2026-11-27 --out feedback-2026-11-27.jsonl.enc
  sigcare-templates generate-key                 new SIGCARE_TEMPLATE_ENCRYPTION_KEY
  sigcare-templates rekey                        re-encrypt the store with the current key
  sigcare-templates learn [--month 2026-11] [--dry-run]   run the learning now (normally month-end)
  sigcare-templates model                        summary of the learned rules in use
  sigcare-templates report --month 2026-11       a learning run's report

Exports contain patient data: a local export is written encrypted with the store key
(add --plaintext only where the file stays on an approved, encrypted system); an
s3:// export uses SSE-KMS.

Without --url, feedback is applied directly to the repository (run on the server,
with the same .env as the worker). With --url it goes through the webhook, signed
with SIGCARE_FEEDBACK_JWT_SECRET exactly as the application will sign it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid

from . import lifecycle as lc
from .config import TemplateConfig
from .engine import TemplateEngine, get_engine


def _engine() -> TemplateEngine:
    engine = get_engine()
    if engine is None:
        sys.exit('Template repository is off: set SIGCARE_TEMPLATES_ENABLED=true (and the store settings).')
    return engine


def _post(url: str, body: dict) -> tuple[int, dict]:
    import os

    import jwt
    import requests
    secret = os.getenv('SIGCARE_FEEDBACK_JWT_SECRET', '')
    if len(secret) < 32:
        sys.exit('Set SIGCARE_FEEDBACK_JWT_SECRET (32+ characters) to sign webhook calls.')
    now = int(time.time())
    claims = {'iat': now, 'exp': now + 300, 'code': str(uuid.uuid4())}
    if os.getenv('SIGCARE_FEEDBACK_JWT_ISSUER'):
        claims['iss'] = os.environ['SIGCARE_FEEDBACK_JWT_ISSUER']
    token = jwt.encode(claims, secret, algorithm='HS256')
    header = os.getenv('SIGCARE_FEEDBACK_TOKEN_HEADER', 'ACCESS-TOKEN')
    res = requests.post(url, json=body, headers={header: token}, timeout=30)
    try:
        return res.status_code, res.json()
    except ValueError:
        return res.status_code, {'raw': res.text[:500]}


def _summary(t: dict) -> str:
    return (f"{t['template_id']} v{t['version']:<3} {t['status']:<12} approvals={t.get('reviewed_docs', 0):<3} "
            f"changes={t.get('change_requests', 0)} identified={t.get('identified_at')} "
            f"source={t.get('mapping_source')} site={t.get('site') or '-'}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog='sigcare-templates', description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    ls = sub.add_parser('list')
    ls.add_argument('--status', choices=[lc.PROVISIONAL, lc.ACTIVE, lc.SUSPECT, lc.SUPERSEDED])
    show = sub.add_parser('show')
    show.add_argument('template_id')
    show.add_argument('--version', type=int)
    sub.add_parser('housekeeping')
    sub.add_parser('retrain', help='retrain templates with new feedback in their review window now')
    sub.add_parser('generate-key', help='print a new 32-byte encryption key (base64)')
    sub.add_parser('rekey', help='re-encrypt every store file with the current key')
    learn = sub.add_parser('learn', help='run the learning from all collected feedback now')
    learn.add_argument('--month', help='label for the run (default: this month)')
    learn.add_argument('--dry-run', action='store_true', help='evaluate only; change nothing')
    sub.add_parser('model', help='summary of the learned rules in use')
    report = sub.add_parser('report', help="a learning run's report")
    report.add_argument('--month', required=True)

    fb = sub.add_parser('feedback')
    fsub = fb.add_subparsers(dest='fcmd', required=True)
    submit = fsub.add_parser('submit', help='submit approved output from a JSON file (a prescription record, a job result or a list)')
    submit.add_argument('path')
    submit.add_argument('--url')
    approve = fsub.add_parser('approve', help='approve an extraction exactly as it was sent')
    approve.add_argument('--extraction-id', required=True)
    approve.add_argument('--by', required=True, help='approved_by recorded for audit')
    approve.add_argument('--url')
    export = fsub.add_parser('export', help='stored feedback for one month or one day, as JSON lines')
    period = export.add_mutually_exclusive_group(required=True)
    period.add_argument('--month', help='YYYY-MM')
    period.add_argument('--date', help='YYYY-MM-DD (the feedback folder of that day)')
    export.add_argument('--out', required=True, help='file path, or s3://bucket/key')
    export.add_argument('--plaintext', action='store_true',
                        help='write a local export unencrypted (contains patient data)')
    a = p.parse_args(argv)

    if a.cmd == 'generate-key':
        from .crypto import generate_key
        print(generate_key())
        return 0

    if a.cmd == 'learn':
        from .feedback import Relearner, textract_reader
        from .learning import run_learning
        engine = _engine()
        relearner = None if a.dry_run else Relearner(engine, textract_reader(engine.cfg.region))
        print(json.dumps(run_learning(engine, relearner, a.month, dry_run=a.dry_run), indent=2))
        return 0

    if a.cmd == 'model':
        from .learning import load_model, rule_count
        model = load_model(_engine().store)
        if not model:
            print('No learned rules yet.')
            return 0
        print(json.dumps({'version': model.get('version'), 'created_at': model.get('created_at'),
                          'trained_on': model.get('trained_on'), 'rules': rule_count(model),
                          'ocr_rules': len(model.get('ocr_rules', [])),
                          'handwriting_rules': len(model.get('handwriting_rules', [])),
                          'handwriting_policies': len(model.get('handwriting_policies', [])),
                          'vocabulary': {k: len(v) for k, v in model.get('vocabulary', {}).items()},
                          'evaluation': model.get('evaluation')}, indent=2))
        return 0

    if a.cmd == 'report':
        item = _engine().store.get(f'REPORT#{a.month}', 'REPORT')
        print(json.dumps(json.loads(item['report_json']), indent=2) if item else f'No report for {a.month}.')
        return 0 if item else 1

    if a.cmd == 'rekey':
        store = _engine().store
        if not hasattr(store, 'rekey'):
            sys.exit('This store has nothing to re-encrypt.')
        print(f'{store.rekey()} files re-encrypted with the current key')
        return 0

    if a.cmd == 'list':
        engine = _engine()
        statuses = [a.status] if a.status else [lc.PROVISIONAL, lc.ACTIVE, lc.SUSPECT, lc.SUPERSEDED]
        for status in statuses:
            for t in engine.store.query_gsi1(f'STATUS#{status}'):
                print(_summary(t))
        return 0

    if a.cmd == 'show':
        engine = _engine()
        t = engine.get_template(a.template_id, a.version) if a.version else engine.latest_version(a.template_id)
        if not t:
            print('not found', file=sys.stderr)
            return 1
        window = engine.window(a.template_id)
        print(json.dumps({**{k: v for k, v in t.items() if k not in ('pk', 'sk', 'gsi1pk', 'gsi1sk')},
                          **({'review_window': {k: v for k, v in window.items()
                                                if k not in ('pk', 'sk', 'gsi1pk', 'gsi1sk', 'members')}}
                             if window else {})}, indent=2))
        return 0

    if a.cmd == 'retrain':
        from .feedback import Relearner, textract_reader
        engine = _engine()
        print(json.dumps(Relearner(engine, textract_reader(engine.cfg.region)).retrain_windows(), indent=2))
        return 0

    if a.cmd == 'housekeeping':
        from .feedback import Relearner, textract_reader
        engine = _engine()
        print(json.dumps(engine.housekeeping(remapper=Relearner(engine, textract_reader(engine.cfg.region))),
                         indent=2))
        return 0

    # feedback
    if a.fcmd == 'export':
        from .feedback import FeedbackService
        rows = FeedbackService(_engine()).export(month=a.month, day=a.date)
        text = ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows)
        if a.out.startswith('s3://'):
            import boto3
            bucket, _, key = a.out[5:].partition('/')
            boto3.client('s3', region_name=TemplateConfig.from_env().region).put_object(
                Bucket=bucket, Key=key, Body=text.encode('utf-8'), ServerSideEncryption='aws:kms')
        elif a.plaintext:
            print('WARNING: writing patient data unencrypted', file=sys.stderr)
            with open(a.out, 'w', encoding='utf-8') as fh:
                fh.write(text)
        else:
            import os
            cipher = _engine().store.cipher
            with open(a.out, 'wb') as fh:
                fh.write(cipher.encrypt(text.encode('utf-8'), os.path.basename(a.out)))
        print(f'{len(rows)} feedback records written to {a.out}'
              + ('' if a.out.startswith('s3://') or a.plaintext else ' (encrypted with the store key)'))
        return 0

    if a.fcmd == 'approve':
        engine = _engine()
        ledger = engine.get_extraction(a.extraction_id)
        if not ledger:
            sys.exit(f'No record of extraction {a.extraction_id}')
        body = {'feedback_id': f'manual-{uuid.uuid4()}', 'extraction_id': a.extraction_id,
                'approved_by': a.by, 'approved_record': ledger['output']}
    else:
        with open(a.path, encoding='utf-8') as fh:
            body = json.load(fh)

    if a.url:
        status, result = _post(a.url, body)
        print(json.dumps(result, indent=2))
        return 0 if status in (200, 207) else 1

    from .feedback import ExtractionNotFound, FeedbackService, FeedbackValidationError, split_payload
    service = FeedbackService(_engine())
    items = split_payload(body)
    failed = 0
    for item in items:
        try:
            print(json.dumps(service.submit(item, source='cli'), indent=2))
        except (FeedbackValidationError, ExtractionNotFound) as exc:
            failed += 1
            print(json.dumps({'feedback_id': item.get('feedback_id') if isinstance(item, dict) else None,
                              'status': 'rejected', 'errors': getattr(exc, 'errors', [str(exc)])}, indent=2))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
