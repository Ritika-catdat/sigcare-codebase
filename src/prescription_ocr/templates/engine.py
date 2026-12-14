"""Template repository engine: match or create a template for each prescription,
apply its learned labels during extraction, flag outputs from new templates and
keep a ledger of what was sent so approved records can be compared with it.

Flow for one prescription (Textract has already run):
  1. Build the page's label inventory and layout fingerprint.
  2. Compare with stored templates:
       exact layout or similarity >= strong  -> use that template
       similarity between min and strong     -> Nova Lite confirms (or not)
       otherwise                             -> new template
  3. New template: labels the extraction rules already know are mapped directly;
     Nova Lite maps the rest. The template is saved straight away as provisional and
     its review window opens (7 days or 20 feedbacks, whichever comes first).
  4. Extraction runs with the template's labels added to the rules; patient fields
     still empty are read from the template's label positions.
  5. Outputs from templates in review (provisional/suspect) carry a review reason until
     the window ends; every feedback in the window retrains the template (feedback.py).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ..schemas import BASE_PATIENT, BASE_TABLES, map_headers, match_score, norm
from . import lifecycle as lc
from .fingerprint import compact, label_inventory, layout_hash, same_site, similarity, site_key, site_name
from .nova import NovaLite
from .store import ConditionFailed, Put, Store, Update, make_store

LOG = logging.getLogger(__name__)

IDENTITY_FIELDS = ('name', 'date_of_birth', 'prisoner_number')
NEEDS_DIGIT = {'age', 'date_of_birth', 'prisoner_number'}
MIN_LABELS = 3
CACHE_SECONDS = 60


def template_pk(template_id: str) -> str:
    return f'TEMPLATE#{template_id}'


def version_sk(version: int) -> str:
    return f'V#{int(version):04d}'


def window_pk(template_id: str) -> str:
    return f'WINDOW#{template_id}'


def window_item(template_id: str, version: int, started_at: str, window_no: int = 1) -> dict[str, Any]:
    """The review window of a new (or newly corrected) template: 7 days or 20 feedbacks.
    Holds counts, feedback ids and field names only - no patient data."""
    return {'pk': window_pk(template_id), 'sk': 'WINDOW', 'template_id': template_id, 'window_no': window_no,
            'version': int(version), 'current_version': int(version), 'started_at': started_at, 'state': 'open',
            'feedback': 0, 'approvals': 0, 'corrections': 0, 'members': [],
            'retrain_requested': 0, 'retrain_done': 0, 'retrains': 0}


def mapping_signature(inventory: list[dict], mapping: dict) -> dict:
    """What a mapping reads, independent of label ids and box positions on one page."""
    by_id = {i['id']: i for i in inventory}
    patient = {f: [by_id[s['label']]['norm'], s.get('position', 'right')]
               for f, s in (mapping.get('patient') or {}).items() if s.get('label') in by_id}
    tables = {k: {f: by_id[lid]['norm'] for f, lid in cols.items() if lid in by_id}
              for k, cols in (mapping.get('tables') or {}).items()}
    return {'patient': patient, 'tables': {k: v for k, v in tables.items() if v}}


def status_fields(status: str, template_id: str, version: int, when: str) -> dict[str, Any]:
    return {'status': status, 'gsi1pk': f'STATUS#{status}', 'gsi1sk': f'{template_id}#{int(version):04d}',
            'status_changed_at': when}


@dataclass
class TemplateMatch:
    template: dict | None
    route: str                                # exact | strong | nova_confirmed | unconfirmed | new | skipped | error
    score: float = 0.0
    is_new: bool = False
    notes: list[str] = field(default_factory=list)
    filled_fields: list[str] = field(default_factory=list)

    @property
    def status(self) -> str | None:
        return self.template.get('status') if self.template else None


class TemplateEngine:
    def __init__(self, cfg, store: Store | None = None, nova: NovaLite | None = None):
        self.cfg = cfg
        self.store = store or make_store(cfg)
        self._nova = nova
        self._cache: tuple[float, list[dict]] | None = None
        self._cache_lock = threading.Lock()
        self._create_lock = threading.Lock()
        self._model: tuple[float, dict | None] | None = None

    # ------------------------------------------------------------------ helpers
    @property
    def nova(self) -> NovaLite | None:
        if not self.cfg.nova_enabled:
            return None
        if self._nova is None:
            self._nova = NovaLite(self.cfg)
        return self._nova

    def invalidate(self) -> None:
        with self._cache_lock:
            self._cache = None

    def usable_templates(self) -> list[dict]:
        with self._cache_lock:
            if self._cache and time.monotonic() - self._cache[0] < CACHE_SECONDS:
                return self._cache[1]
        items: list[dict] = []
        for status in lc.USABLE_STATUSES:
            items += self.store.query_gsi1(f'STATUS#{status}')
        latest: dict[str, dict] = {}
        for item in items:
            current = latest.get(item['template_id'])
            if not current or int(item['version']) > int(current['version']):
                latest[item['template_id']] = item
        out = list(latest.values())
        with self._cache_lock:
            self._cache = (time.monotonic(), out)
        return out

    def get_template(self, template_id: str, version: int) -> dict | None:
        return self.store.get(template_pk(template_id), version_sk(version))

    def latest_version(self, template_id: str) -> dict | None:
        versions = self.store.query_pk(template_pk(template_id))
        return max(versions, key=lambda t: int(t['version'])) if versions else None

    # ------------------------------------------------------------------ matching
    def resolve(self, doc, extraction_id: str, site: str | None = None) -> TemplateMatch:
        """Find or create the template for this page. Never raises.

        site: the establishment read from the page header. Templates are kept per form
        layout per site, so a page is only matched against templates of the same site."""
        try:
            return self._resolve(doc, extraction_id, site)
        except Exception as exc:
            LOG.exception('Template check failed for %s', extraction_id)
            return TemplateMatch(None, 'error', notes=[f'Template check could not run: {type(exc).__name__}'])

    def site_templates(self, skey: str) -> list[dict]:
        """Usable templates of one site ("" = pages whose site could not be read)."""
        return [t for t in self.usable_templates() if same_site(t.get('site_key') or '', skey)]

    def _resolve(self, doc, extraction_id, site=None) -> TemplateMatch:
        inventory = label_inventory(doc)
        if len(inventory) < MIN_LABELS:
            return TemplateMatch(None, 'skipped', notes=['Too few printed labels to identify the form template'])
        skey = site_key(site)
        lhash = layout_hash(inventory, skey)

        lock = self.store.get(f'LAYOUT#{lhash}', 'LOCK')
        if lock:
            template = self.latest_version(lock['template_id'])
            if template and template['status'] in lc.USABLE_STATUSES:
                return TemplateMatch(self._maybe_promote(template), 'exact', 1.0)

        scored = sorted(((similarity(inventory, t.get('inventory') or []), t) for t in self.site_templates(skey)),
                        key=lambda x: x[0], reverse=True)
        if scored and scored[0][0] >= self.cfg.match_strong:
            return TemplateMatch(self._maybe_promote(scored[0][1]), 'strong', scored[0][0])

        shortlist = [(s, t) for s, t in scored[:self.cfg.shortlist_size] if s >= self.cfg.match_min]
        if shortlist:
            nova = self.nova
            if nova:
                try:
                    chosen, confidence = nova.confirm_match(
                        compact(inventory), [(t['template_id'], t.get('inventory') or []) for _, t in shortlist])
                    if chosen:
                        best = next((s, t) for s, t in shortlist if t['template_id'] == chosen)
                        return TemplateMatch(self._maybe_promote(best[1]), 'nova_confirmed', best[0])
                except Exception as exc:  # NovaError, or an answer in an unexpected shape
                    LOG.warning('Nova Lite match check failed: %s: %s', type(exc).__name__, exc)
                    best_score, best = shortlist[0]
                    return TemplateMatch(self._maybe_promote(best), 'unconfirmed', best_score,
                                         notes=['Template match not confirmed '
                                                f'(similarity {best_score:.2f}); Nova Lite unavailable'])
            else:
                best_score, best = shortlist[0]
                return TemplateMatch(self._maybe_promote(best), 'unconfirmed', best_score,
                                     notes=['Template match not confirmed '
                                            f'(similarity {best_score:.2f})'])

        return self._create(doc, inventory, lhash, extraction_id, site, skey)

    # ------------------------------------------------------------------ creation
    @staticmethod
    def rule_mapping(inventory: list[dict], certain_only: bool = False) -> dict:
        """Labels the existing extraction rules recognise.

        certain_only keeps exact label matches only; approximate ones ("Medicine" for
        medication name) are left for Nova Lite to decide."""
        mapping: dict[str, Any] = {'patient': {}, 'tables': {}}
        used: set[str] = set()
        for fld, aliases in BASE_PATIENT.items():
            best = max(((match_score(i['text'], aliases), i) for i in inventory
                        if i['kind'] != 'column_header' and i['id'] not in used), key=lambda x: x[0], default=None)
            if best and best[0] >= .9:
                used.add(best[1]['id'])
                mapping['patient'][fld] = {'label': best[1]['id'], 'position': 'right'}
        tables: dict[int, list[dict]] = {}
        for item in inventory:
            if item['kind'] == 'column_header' and item.get('table_kind'):
                tables.setdefault(item['table'], []).append(item)
        for headers in tables.values():
            kind = headers[0]['table_kind']
            cols = map_headers([h['text'] for h in headers], BASE_TABLES[kind])
            for fld, idx in cols.items():
                if certain_only and match_score(headers[idx]['text'], BASE_TABLES[kind][fld]) < 1.0:
                    continue
                mapping['tables'].setdefault(kind, {}).setdefault(fld, headers[idx]['id'])
        return mapping

    @staticmethod
    def _gaps(inventory: list[dict], mapping: dict) -> bool:
        if any(f not in mapping['patient'] for f in IDENTITY_FIELDS):
            return True
        mapped = {lid for cols in mapping['tables'].values() for lid in cols.values()}
        return any(i['kind'] == 'column_header' and i['id'] not in mapped for i in inventory)

    @staticmethod
    def merge_mapping(base: dict, extra: dict) -> dict:
        out = json.loads(json.dumps(base))
        used = {s['label'] for s in out['patient'].values()} | \
               {lid for cols in out['tables'].values() for lid in cols.values()}
        for fld, spec in (extra.get('patient') or {}).items():
            if fld not in out['patient'] and spec['label'] not in used:
                out['patient'][fld] = spec
                used.add(spec['label'])
        for kind, cols in (extra.get('tables') or {}).items():
            for fld, lid in cols.items():
                if fld not in out['tables'].get(kind, {}) and lid not in used:
                    out['tables'].setdefault(kind, {})[fld] = lid
                    used.add(lid)
        return out

    @staticmethod
    def build_template_body(inventory: list[dict], mapping: dict) -> dict:
        by_id = {i['id']: i for i in inventory}
        patient_aliases, anchors, table_aliases = {}, {}, {}
        for fld, spec in mapping['patient'].items():
            label = by_id[spec['label']]
            anchors[fld] = {'text': label['text'], 'norm': label['norm'], 'page': label['page'],
                            'box': label['box'], 'position': spec.get('position', 'right')}
            if match_score(label['text'], BASE_PATIENT[fld]) < 1.0:
                patient_aliases[fld] = [label['text']]
        for kind, cols in mapping['tables'].items():
            for fld, lid in cols.items():
                label = by_id[lid]
                if match_score(label['text'], BASE_TABLES[kind][fld]) < 1.0:
                    table_aliases.setdefault(kind, {})[fld] = [label['text']]
        return {'patient_aliases': patient_aliases, 'table_aliases': table_aliases, 'anchors': anchors,
                'mapping': mapping}

    def _create(self, doc, inventory, lhash, extraction_id, site=None, skey='') -> TemplateMatch:
        with self._create_lock:
            # Another thread may have created a matching template while this one waited.
            self.invalidate()
            lock = self.store.get(f'LAYOUT#{lhash}', 'LOCK')
            if lock:
                template = self.latest_version(lock['template_id'])
                if template and template['status'] in lc.USABLE_STATUSES:
                    return TemplateMatch(template, 'exact', 1.0)
            scored = sorted(((similarity(inventory, t.get('inventory') or []), t) for t in self.site_templates(skey)),
                            key=lambda x: x[0], reverse=True)
            if scored and scored[0][0] >= self.cfg.match_strong:
                return TemplateMatch(scored[0][1], 'strong', scored[0][0])

            notes, source = [], 'rules'
            mapping = self.rule_mapping(inventory, certain_only=True)
            if self._gaps(inventory, mapping) and self.nova:
                try:
                    nova_map = self.nova.map_fields(compact(inventory), known=mapping)
                    mapping = self.merge_mapping(mapping, nova_map)
                    source = 'rules+nova'
                except Exception as exc:  # NovaError, or an answer in an unexpected shape
                    LOG.warning('Nova Lite field mapping failed: %s: %s', type(exc).__name__, exc)
                    notes.append('New template mapped by rules only; Nova Lite unavailable')
            # Whatever is still unmapped keeps the rules' approximate reading.
            mapping = self.merge_mapping(mapping, self.rule_mapping(inventory))

            template_id = f'tpl_{lhash[:12]}'
            when = lc.iso(lc.now_utc())
            template = {
                'pk': template_pk(template_id), 'sk': version_sk(1),
                **status_fields(lc.PROVISIONAL, template_id, 1, when),
                'template_id': template_id, 'version': 1, 'identified_at': when,
                # The establishment (not personal data): templates are per layout per site.
                'site': site_name(site), 'site_key': skey,
                'reviewed_docs': 0, 'change_requests': 0,
                'layout_hash': lhash, 'inventory': compact(inventory),
                **self.build_template_body(inventory, mapping),
                'mapping_source': source, 'created_from': extraction_id,
            }
            try:
                self.store.transact([
                    Put({'pk': f'LAYOUT#{lhash}', 'sk': 'LOCK', 'template_id': template_id, 'created_at': when},
                        if_absent=True),
                    Put(template, if_absent=True),
                    Put(window_item(template_id, 1, when)),
                ])
            except ConditionFailed:
                # Created by another process in the meantime: use theirs.
                lock = self.store.get(f'LAYOUT#{lhash}', 'LOCK')
                existing = self.latest_version(lock['template_id']) if lock else None
                if existing:
                    return TemplateMatch(existing, 'exact', 1.0)
                raise
            self.invalidate()
            LOG.info('New template %s created from %s (%s)', template_id, extraction_id, source)
            return TemplateMatch(template, 'new', 0.0, is_new=True, notes=notes)

    # ------------------------------------------------------------------ lifecycle
    def window(self, template_id: str) -> dict | None:
        return self.store.get(window_pk(template_id), 'WINDOW')

    def ensure_window(self, template: dict | None) -> dict | None:
        """The template's review window; opened for a provisional template stored without one."""
        if not template:
            return None
        window = self.window(template['template_id'])
        if window or template.get('status') != lc.PROVISIONAL:
            return window
        item = window_item(template['template_id'], int(template['version']),
                           template.get('window_started_at') or template['identified_at'])
        item.update(feedback=int(template.get('reviewed_docs') or 0) + int(template.get('change_requests') or 0),
                    approvals=int(template.get('reviewed_docs') or 0),
                    corrections=int(template.get('change_requests') or 0))
        try:
            self.store.put(item, if_absent=True)
        except ConditionFailed:
            pass
        return self.window(template['template_id'])

    def _maybe_promote(self, template: dict) -> dict:
        window = self.ensure_window(template)
        if not lc.promotion_route(template, window, lc.now_utc(), self.cfg):
            return template
        promoted = self.try_promote(template['template_id'], int(template['version']))
        return self.get_template(template['template_id'], int(template['version'])) if promoted else template

    def try_promote(self, template_id: str, version: int, now=None) -> str | None:
        """Make a provisional template active once its review window has ended (7 days with at
        least 1 feedback, or 20 feedbacks) and retraining on the window's feedback has finished."""
        now = now or lc.now_utc()
        template = self.get_template(template_id, version)
        window = self.ensure_window(template)
        route = lc.promotion_route(template, window, now, self.cfg) if template else None
        if not route:
            return None
        when = lc.iso(now)
        try:
            self.store.transact([
                Update(template_pk(template_id), version_sk(version), expect={'status': lc.PROVISIONAL},
                       set={**status_fields(lc.ACTIVE, template_id, version, when),
                            'promoted_at': when, 'promoted_by': route,
                            'window_feedback': int(window.get('feedback') or 0)}),
                Update(window_pk(template_id), 'WINDOW',
                       expect={'state': 'open', 'window_no': window.get('window_no'),
                               'retrain_requested': window.get('retrain_requested', 0)},
                       set={'state': 'closed', 'closed_by': route, 'closed_at': when, 'promoted_version': version},
                       remove=('gsi1pk', 'gsi1sk')),
            ])
        except ConditionFailed:
            return None
        # The window's cached label evidence is no longer needed.
        for member in window.get('members') or []:
            try:
                self.store.delete_record(f"EVIDENCE#{member['feedback_id']}", 'EVIDENCE')
            except Exception:
                LOG.debug('Could not delete evidence for %s', member.get('feedback_id'), exc_info=True)
        self.invalidate()
        LOG.info('Template %s v%s promoted to active (%s, %s feedbacks)', template_id, version, route,
                 window.get('feedback'))
        return route

    # ------------------------------------------------------------------ extraction support
    @staticmethod
    def overlay(match: TemplateMatch | None) -> tuple[dict, dict] | None:
        if not match or not match.template:
            return None
        return match.template.get('patient_aliases') or {}, match.template.get('table_aliases') or {}

    def fill_from_anchors(self, doc, patient: dict, match: TemplateMatch | None) -> list[str]:
        """Read patient fields the rules left empty from the template's label positions."""
        if not match or not match.template:
            return []
        filled = []
        label_norms = {i['norm'] for i in match.template.get('inventory') or []}
        for fld, anchor in (match.template.get('anchors') or {}).items():
            current = patient.get(fld) or {}
            if current.get('value'):
                continue
            value, provenance = read_at_anchor(doc, anchor, label_norms)
            if value and (fld not in NEEDS_DIGIT or any(ch.isdigit() for ch in value)):
                patient[fld] = {'value': value, 'provenance': provenance}
                filled.append(fld)
        match.filled_fields = filled
        return filled

    def review_reasons(self, match: TemplateMatch | None) -> list[str]:
        if not match:
            return []
        reasons = list(match.notes)
        if match.template:
            window = None
            if match.template.get('status') in (lc.PROVISIONAL, lc.SUPERSEDED):
                try:
                    window = self.window(match.template['template_id'])
                except Exception:
                    LOG.debug('Could not read the review window', exc_info=True)
            reason = lc.review_reason(match.template, self.cfg, window)
            if reason:
                reasons.insert(0, reason)
        return reasons

    @staticmethod
    def metadata(match: TemplateMatch | None) -> dict | None:
        if not match:
            return None
        t = match.template or {}
        return {'template_id': t.get('template_id'), 'template_version': t.get('version'),
                'template_status': t.get('status'), 'template_site': t.get('site'), 'match_route': match.route,
                'match_score': match.score, 'new_template': match.is_new,
                'filled_from_template': match.filled_fields}

    # ------------------------------------------------------------------ learned rules
    def invalidate_model(self) -> None:
        with self._cache_lock:
            self._model = None

    def learned_model(self) -> dict | None:
        """The current rules from the month-end learning run (cached for 10 minutes)."""
        with self._cache_lock:
            if self._model and time.monotonic() - self._model[0] < 600:
                return self._model[1]
        from .learning import load_model
        model = load_model(self.store)
        with self._cache_lock:
            self._model = (time.monotonic(), model)
        return model

    def apply_learned(self, output: dict, match: TemplateMatch | None) -> tuple[dict, list[dict]]:
        """Apply learned OCR / handwriting rules to the output. Never raises; never clears a flag."""
        # One switch for the whole loop: with the feedback loop off, no learned rule is used.
        if not (self.cfg.feedback_enabled and self.cfg.apply_learned_rules):
            return output, []
        try:
            from .learning import apply_model
            from ..output_contract import refresh_measures
            template_id = (match.template or {}).get('template_id') if match else None
            out, changes = apply_model(output, template_id, self.learned_model())
            # A corrected dose, duration or quantity changes its amount and unit too.
            return (refresh_measures(out) if changes else out), changes
        except Exception:
            LOG.exception('Could not apply learned rules; output left as extracted')
            return output, []

    def record_extraction(self, extraction_id: str, match: TemplateMatch | None, output: dict,
                          source: dict | None = None, raw_output: dict | None = None,
                          learned_changes: list | None = None) -> None:
        """Keep what was sent downstream so an approved record can be compared with it."""
        now = lc.now_utc()
        t = (match.template if match else None) or {}
        location = (source or {}).get('prescription_location') or output.get('prescription_location')
        ttl = int((now + timedelta(days=self.cfg.ledger_ttl_days)).timestamp())
        if location:
            # Lets an approved record be matched by its own prescription_location.
            self.store.put({'pk': f'LOCATION#{location}', 'sk': 'INDEX', 'extraction_id': extraction_id,
                            'ttl': ttl})
        self.store.put({
            'pk': f'EXTRACTION#{extraction_id}', 'sk': 'SNAPSHOT',
            'extraction_id': extraction_id,
            'template_id': t.get('template_id'), 'template_version': t.get('version'),
            'template_status_at_extraction': t.get('status'),
            'template_meta': {**(self.metadata(match) or {}), 'learned_corrections': len(learned_changes or [])}
            if match else None,
            'prescription_location': location,
            'output_json': json.dumps(output, ensure_ascii=False, default=str),
            # What extraction produced before learned rules changed it (only when they did):
            # the month-end run learns and tests rules against this.
            'raw_output_json': json.dumps(raw_output, ensure_ascii=False, default=str) if learned_changes else None,
            'learned_changes': learned_changes or [],
            'extracted_at': lc.iso(now),
            'ttl': ttl,
        })

    def extraction_id_for_location(self, location: str) -> str | None:
        item = self.store.get(f'LOCATION#{location}', 'INDEX')
        if not item or (item.get('ttl') and int(item['ttl']) < time.time()):
            return None
        return item.get('extraction_id')

    def get_extraction(self, extraction_id: str) -> dict | None:
        item = self.store.get(f'EXTRACTION#{extraction_id}', 'SNAPSHOT')
        if item and item.get('ttl') and int(item['ttl']) < time.time():
            return None
        if item:
            item['output'] = json.loads(item.pop('output_json'))
            raw = item.pop('raw_output_json', None)
            item['raw_output'] = json.loads(raw) if raw else None
        return item

    # ------------------------------------------------------------------ housekeeping
    def housekeeping(self, now=None, sns_client=None, remapper=None) -> dict:
        """Retrain templates with new feedback in their review window, promote templates whose
        window has ended, alert on unreviewed ones, run queued relearning."""
        now = now or lc.now_utc()
        retrained = remapper.retrain_windows() if remapper and self.cfg.feedback_enabled else []
        promoted, stale, failed, waiting = [], [], [], 0
        for t in self.store.query_gsi1(f'STATUS#{lc.PROVISIONAL}'):
            route = self.try_promote(t['template_id'], int(t['version']), now=now)
            if route:
                promoted.append({'template_id': t['template_id'], 'version': int(t['version']), 'promoted_by': route})
                continue
            waiting += 1
            window = self.window(t['template_id']) or {}
            if window.get('retrain_failed'):
                failed.append({'template_id': t['template_id'], 'version': int(t['version']),
                               'error': window.get('last_retrain_error')})
            started = window.get('started_at') or t['identified_at']
            age = now - lc.parse_iso(started)
            if age >= timedelta(days=self.cfg.stale_alert_days) and int(window.get('feedback') or 0) == 0:
                stale.append({'template_id': t['template_id'], 'version': int(t['version']), 'days': age.days})
        if (stale or failed) and self.cfg.alert_topic_arn:
            lines = [f"- {s['template_id']} v{s['version']}: {s['days']} days without feedback" for s in stale]
            lines += [f"- {f['template_id']} v{f['version']}: retraining failed ({f['error']})" for f in failed]
            try:
                import boto3
                (sns_client or boto3.client('sns', region_name=self.cfg.region)).publish(
                    TopicArn=self.cfg.alert_topic_arn,
                    Subject=f'SigCare OCR: {len(stale) + len(failed)} new template(s) still flagged for review',
                    Message='Still flagging every output of these templates:\n' + '\n'.join(lines))
            except Exception:
                LOG.exception('Could not publish the stale-template alert')
        relearned = (remapper.run_pending(self.cfg.remap_batch_size)
                     if remapper and self.cfg.relearn_mode == 'immediate' else [])
        learning = None
        if self.cfg.feedback_enabled:
            from .learning import maybe_run
            learning = maybe_run(self, remapper, now)
        # Storage limitation: expired ledger records and feedback past its retention period are deleted.
        purged = self.store.purge(time.time(), self.cfg.feedback_retention_days)
        summary = {'retrained': retrained, 'promoted': promoted, 'still_provisional': waiting, 'stale_alerts': stale,
                   'retrain_failed': failed, 'relearned': relearned, 'purged': purged, 'learning': learning}
        if retrained or promoted or stale or failed or relearned or learning or any(purged.values()):
            LOG.info('Template housekeeping: %s', json.dumps(summary))
        return summary


# ---------------------------------------------------------------------------
# Reading a value at a template anchor
# ---------------------------------------------------------------------------
def _centre(box: dict) -> tuple[float, float]:
    return box.get('Left', 0) + box.get('Width', 0) / 2, box.get('Top', 0) + box.get('Height', 0) / 2


def read_at_anchor(doc, anchor: dict, label_norms: set[str] | None = None):
    """Text of the value beside a template label on this page, with provenance."""
    label_norms = label_norms or set()
    target = (anchor['box'][0] + anchor['box'][2] / 2, anchor['box'][1] + anchor['box'][3] / 2)
    candidates = []
    for line in doc.lines(anchor.get('page', 1)):
        text = line.get('Text', '')
        head = text.split(':', 1)[0]
        if match_score(head, [anchor['text']]) >= .9:
            cx, cy = _centre(doc.reading_box(line))
            candidates.append(((cx - target[0]) ** 2 + (cy - target[1]) ** 2, line))
    if not candidates:
        return None, None
    _, line = min(candidates, key=lambda x: x[0])
    lb = doc.reading_box(line)
    position = anchor.get('position', 'right')

    if position == 'same_cell' or (position == 'right' and ':' in line.get('Text', '')
                                   and line.get('Text', '').split(':', 1)[1].strip()):
        rest = line.get('Text', '').split(':', 1)[1].strip() if ':' in line.get('Text', '') else ''
        if rest and norm(rest) not in label_norms:
            words = [w for w in doc.child_words(line) if w.get('Text', '') in rest.split()]
            return rest, doc.provenance([w['Id'] for w in words] or [line['Id']])

    own = {w['Id'] for w in doc.child_words(line)}
    page_words = [w for w in doc.pages.get(line.get('Page', 1), []) if w.get('BlockType') == 'WORD' and w['Id'] not in own]
    top, height = lb.get('Top', 0), lb.get('Height', 0) or .01
    right = lb.get('Left', 0) + lb.get('Width', 0)

    if position == 'below':
        left_edge, right_edge = lb.get('Left', 0) - .03, right + .25
        below = []
        for w in page_words:
            b = doc.reading_box(w)
            if top + height * .8 <= b.get('Top', 0) <= top + height * 3 and left_edge <= b.get('Left', 0) <= right_edge:
                below.append(w)
        if below:
            first_row = min(doc.reading_box(w).get('Top', 0) for w in below)
            row = [w for w in below if doc.reading_box(w).get('Top', 0) <= first_row + height * .6]
            row.sort(key=lambda w: doc.reading_box(w).get('Left', 0))
            text = ' '.join(w.get('Text', '') for w in row).strip()
            if text and norm(text) not in label_norms:
                return text, doc.provenance([w['Id'] for w in row])
        return None, None

    # Right of the label, on the same row, until a gap or the next label.
    row = []
    for w in page_words:
        b = doc.reading_box(w)
        middle = b.get('Top', 0) + b.get('Height', 0) / 2
        if top - height * .3 <= middle <= top + height * 1.3 and right - .01 <= b.get('Left', 0) <= right + .4:
            row.append(w)
    row.sort(key=lambda w: doc.reading_box(w).get('Left', 0))
    kept, last_right = [], right
    for w in row:
        b = doc.reading_box(w)
        if b.get('Left', 0) - last_right > .08:
            break
        if kept and norm(' '.join(x.get('Text', '') for x in kept) + ' ' + w.get('Text', '')) in label_norms:
            break
        if norm(w.get('Text', '').rstrip(':')) in label_norms and w.get('Text', '').endswith(':'):
            break
        kept.append(w)
        last_right = b.get('Left', 0) + b.get('Width', 0)
    text = ' '.join(w.get('Text', '') for w in kept).lstrip(':').strip()
    if text and norm(text) not in label_norms:
        return text, doc.provenance([w['Id'] for w in kept])
    return None, None


# ---------------------------------------------------------------------------
# Process-wide engine
# ---------------------------------------------------------------------------
_ENGINE: TemplateEngine | None = None
_ENGINE_LOCK = threading.Lock()


def check_configuration() -> None:
    """Fail at start-up (not per prescription) when templates are on but the encrypted
    store cannot be opened, e.g. no encryption key. Called by the api and the worker."""
    get_engine()


def get_engine() -> TemplateEngine | None:
    """The shared engine, or None when SIGCARE_TEMPLATES_ENABLED is not true.

    Raises crypto.EncryptionConfigError when templates are on without an encryption key:
    the store is never written unencrypted."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            return _ENGINE
        from .config import TemplateConfig
        cfg = TemplateConfig.from_env()
        if not cfg.enabled:
            return None
        _ENGINE = TemplateEngine(cfg)
        return _ENGINE


def reset_engine(engine: TemplateEngine | None = None) -> None:
    """Tests and CLIs: replace the shared engine."""
    global _ENGINE
    with _ENGINE_LOCK:
        _ENGINE = engine
