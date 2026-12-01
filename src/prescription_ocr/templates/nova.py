"""Amazon Nova Lite calls (Bedrock Converse API).

Two jobs, both answered as strict JSON and validated before use:
  * confirm_match - is this page the same form as one of the shortlisted templates?
  * map_fields    - which printed label on this form belongs to which fixed field?

Only the label inventory is sent: printed label texts (already filtered for
personal data, see fingerprint.is_personal) and their positions. Page images and
patient values are never sent, so no personal data reaches Bedrock.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import boto3
from botocore.config import Config as BotoConfig

from ..schemas import BASE_PATIENT, BASE_TABLES

LOG = logging.getLogger(__name__)

# Fixed fields Nova may assign labels to (the output contract's identity fields
# plus the other patient labels the extractor recognises, and every table column).
PATIENT_FIELDS = tuple(BASE_PATIENT)
TABLE_FIELDS = {kind: tuple(schema) for kind, schema in BASE_TABLES.items()}
POSITIONS = ('right', 'below', 'same_cell')

SYSTEM = ('You map printed labels on UK prison prescription forms to a fixed list of fields. '
          'Use only the label ids given. Never invent ids. Answer with one JSON object and nothing else.')


class NovaError(RuntimeError):
    pass


def _inventory_lines(inventory: list[dict]) -> str:
    lines = []
    for item in inventory:
        x, y = item['box'][0], item['box'][1]
        extra = f" table={item['table']} col={item['col']}" if 'table' in item else ''
        lines.append(f"{item['id']} | {item['kind']} | page {item['page']} | x={x:.2f} y={y:.2f}{extra} | {item['text']}")
    return '\n'.join(lines)


def _first_json(text: str) -> dict:
    match = re.search(r'\{.*\}', text or '', re.DOTALL)
    if not match:
        raise NovaError('Nova Lite returned no JSON')
    try:
        value = json.loads(match.group())
    except ValueError as exc:
        raise NovaError(f'Nova Lite returned invalid JSON: {exc}') from exc
    if not isinstance(value, dict):
        raise NovaError('Nova Lite returned JSON that is not an object')
    return value


class NovaLite:
    def __init__(self, cfg, client=None):
        self.cfg = cfg
        self.client = client or boto3.client(
            'bedrock-runtime', region_name=cfg.nova_region,
            config=BotoConfig(read_timeout=cfg.nova_timeout_seconds, connect_timeout=5,
                              retries={'mode': 'adaptive', 'max_attempts': 4}))

    def _ask(self, prompt: str, max_tokens: int = 1500) -> dict:
        content: list[dict[str, Any]] = [{'text': prompt}]
        try:
            response = self.client.converse(
                modelId=self.cfg.nova_model_id,
                system=[{'text': SYSTEM}],
                messages=[{'role': 'user', 'content': content}],
                inferenceConfig={'maxTokens': max_tokens, 'temperature': 0},
            )
        except Exception as exc:
            raise NovaError(f'Nova Lite call failed: {type(exc).__name__}: {exc}') from exc
        parts = response.get('output', {}).get('message', {}).get('content', [])
        return _first_json(' '.join(p.get('text', '') for p in parts if 'text' in p))

    # ------------------------------------------------------------------ matching
    def confirm_match(self, inventory: list[dict],
                      candidates: list[tuple[str, list[dict]]]) -> tuple[str | None, float]:
        blocks = [f'TEMPLATE {tid}\n{_inventory_lines(inv)}' for tid, inv in candidates]
        prompt = (
            'A new prescription page has these printed labels (id | kind | page | position | text):\n'
            f'{_inventory_lines(inventory)}\n\n'
            'Stored form templates:\n\n' + '\n\n'.join(blocks) + '\n\n'
            'Is the new page the same form layout as one of the templates? Wording, order and position of '
            'labels should agree; different patient details do not matter. Reply as '
            '{"match": "<template id or null>", "confidence": <0..1>, "reason": "<short>"}')
        answer = self._ask(prompt, max_tokens=300)
        match = answer.get('match')
        valid = {tid for tid, _ in candidates}
        try:
            confidence = max(0.0, min(1.0, float(answer.get('confidence', 0))))
        except (TypeError, ValueError):
            confidence = 0.0
        return (match if match in valid else None), confidence

    # ------------------------------------------------------------------ mapping
    def map_fields(self, inventory: list[dict], known: dict | None = None,
                   corrected_fields: list[str] | None = None) -> dict:
        """Return {'patient': {field: {'label': id, 'position': p}}, 'tables': {kind: {field: id}}}."""
        tables_spec = '\n'.join(f'  {kind}: {", ".join(fields)}' for kind, fields in TABLE_FIELDS.items())
        prompt = (
            'Printed labels on a prescription form (id | kind | page | position | text):\n'
            f'{_inventory_lines(inventory)}\n\n'
            f'Patient fields: {", ".join(PATIENT_FIELDS)}\n'
            f'Table kinds and their columns:\n{tables_spec}\n\n'
            'For each patient field give the id of the label printed next to its value and where the value '
            'sits relative to the label: "right", "below" or "same_cell" (label and value in one cell). '
            'For each table kind give the id of the column header label for each column. '
            'Use null when the form has no label for a field. Each label id at most once.\n')
        if known:
            prompt += f'\nAlready mapped with certainty (keep these): {json.dumps(known)}\n'
        if corrected_fields:
            # Field names only: the corrected values are personal data and are never sent.
            prompt += ('\nA reviewer corrected these fields on this form, so their labels are not the ones '
                       f'already mapped; find the right labels: {json.dumps(sorted(corrected_fields))}\n')
        prompt += ('\nReply as {"patient": {"<field>": {"label": "<id>", "position": "right"}}, '
                   '"tables": {"<kind>": {"<column>": "<id>"}}}')
        return self.validate_mapping(self._ask(prompt), inventory)

    @staticmethod
    def _label_id(spec) -> str | None:
        """The label id in one answer entry. Nova Lite does not always keep to the reply
        format: a column may come back as "L5", {"label": "L5", ...}, {"id": "L5"} or ["L5"]."""
        if isinstance(spec, dict):
            spec = spec.get('label', spec.get('id'))
        if isinstance(spec, list):
            spec = spec[0] if len(spec) == 1 else None
        return spec if isinstance(spec, str) else None

    @staticmethod
    def validate_mapping(answer: dict, inventory: list[dict]) -> dict:
        ids = {item['id'] for item in inventory}
        used: set[str] = set()
        out: dict[str, Any] = {'patient': {}, 'tables': {}}
        patient = answer.get('patient') if isinstance(answer, dict) else None
        for field, spec in (patient if isinstance(patient, dict) else {}).items():
            if field not in PATIENT_FIELDS or not spec:
                continue
            label = NovaLite._label_id(spec)
            position = spec.get('position', 'right') if isinstance(spec, dict) else 'right'
            if label in ids and label not in used:
                used.add(label)
                out['patient'][field] = {'label': label,
                                         'position': position if position in POSITIONS else 'right'}
        tables = answer.get('tables') if isinstance(answer, dict) else None
        for kind, columns in (tables if isinstance(tables, dict) else {}).items():
            if kind not in TABLE_FIELDS or not isinstance(columns, dict):
                continue
            for field, spec in columns.items():
                label = NovaLite._label_id(spec)
                if field in TABLE_FIELDS[kind] and label in ids and label not in used:
                    used.add(label)
                    out['tables'].setdefault(kind, {})[field] = label
        return out
