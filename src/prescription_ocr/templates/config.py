"""Settings for the template repository, Nova, the feedback loop and monthly learning.

Everything is off by default (SIGCARE_TEMPLATES_ENABLED=false), so extraction
behaves exactly as before until the repository is switched on.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

# Both run in-Region in eu-west-2 (London): prompts never leave the UK.
NOVA_MODELS = {'lite': 'amazon.nova-lite-v1:0', 'pro': 'amazon.nova-pro-v1:0'}


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() == 'true'


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def nova_model_id(choice: str | None = None, explicit: str | None = None) -> str:
    """SIGCARE_NOVA_MODEL=lite|pro picks the model; SIGCARE_NOVA_MODEL_ID overrides with any id."""
    if explicit and explicit.strip():
        return explicit.strip()
    key = (choice or 'lite').strip().lower()
    if key not in NOVA_MODELS:
        raise ValueError(f"SIGCARE_NOVA_MODEL must be one of {sorted(NOVA_MODELS)}, got {choice!r}")
    return NOVA_MODELS[key]


@dataclass(frozen=True)
class TemplateConfig:
    enabled: bool = False
    # Where templates, the ledger, feedback and learned rules are kept. Always encrypted.
    store: str = 's3'                            # s3 | local
    s3_uri: str = ''                             # s3://<bucket>/<prefix>/  (store=s3)
    feedback_s3_uri: str = ''                    # optional: dated feedback files here instead of <s3_uri>/feedback/
    s3_kms_key_id: str = ''                      # optional KMS key for SSE-KMS; default aws/s3 key
    store_dir: str = 'api_outputs/template_store'   # store=local (development, single host)
    region: str = 'eu-west-2'

    # Matching: similarity of the page's label layout to a stored template (0..1).
    match_strong: float = 0.85                   # at or above: use the template, no Nova call
    match_min: float = 0.60                      # between min and strong: Nova confirms
    shortlist_size: int = 3

    # Nova (Amazon Bedrock): lite or pro
    nova_enabled: bool = True
    nova_model: str = 'lite'
    nova_model_id: str = NOVA_MODELS['lite']
    nova_region: str = 'eu-west-2'
    nova_timeout_seconds: int = 60               # Nova only ever receives printed labels, never images or values

    # Template lifecycle
    review_window_days: int = 7
    min_reviewed: int = 1                        # strict: the 7-day end of a review window needs this many feedbacks
    fast_track_reviews: int = 20                 # feedbacks that end a review window before 7 days
    stale_alert_days: int = 14
    alert_topic_arn: str = ''

    # Ledger of what was sent, kept so approved records can be compared with it
    ledger_ttl_days: int = 90
    # Approved records kept as labelled data; deleted after this many days (0 = keep)
    feedback_retention_days: int = 365

    # Feedback loop (webhook + monthly learning): one switch
    feedback_enabled: bool = False
    ocr_similarity: float = 0.80                 # edits at least this similar count as OCR fixes, not template errors
    housekeeping_interval_seconds: int = 3600
    remap_batch_size: int = 10
    relearn_mode: str = 'monthly'                # monthly: corrected templates relearned in the month-end run
                                                 # immediate: relearned at the next hourly housekeeping

    # Monthly learning run (last day of the month, after run_hour local time)
    apply_learned_rules: bool = True             # use the current learned rules during extraction
    learning_timezone: str = 'Europe/London'
    learning_run_hour: int = 22
    learning_min_support: int = 3                # a rule needs at least this many supporting corrections
    learning_min_consistency: float = 0.9        # ... and this share of agreement
    learning_holdout: float = 0.2                # newest share of feedback kept back to test new rules
    learning_max_docs_per_template: int = 5      # documents re-read per corrected template
    window_max_docs: int = 50                    # review window: most recent feedbacks re-read per retrain
                                                 # (a window holds at most ~20; this only caps bursts)

    @classmethod
    def from_env(cls) -> 'TemplateConfig':
        region = os.getenv('AWS_REGION', 'eu-west-2')
        choice = os.getenv('SIGCARE_NOVA_MODEL', 'lite')
        return cls(
            enabled=_bool('SIGCARE_TEMPLATES_ENABLED'),
            store=os.getenv('SIGCARE_TEMPLATE_STORE', 's3').strip().lower(),
            s3_uri=os.getenv('SIGCARE_TEMPLATE_S3_URI', '').strip(),
            feedback_s3_uri=os.getenv('SIGCARE_FEEDBACK_S3_URI', '').strip(),
            s3_kms_key_id=os.getenv('SIGCARE_TEMPLATE_S3_KMS_KEY_ID', '').strip(),
            store_dir=os.getenv('SIGCARE_TEMPLATE_DIR',
                                os.path.join(os.getenv('SIGCARE_API_OUTPUT_DIR', 'api_outputs'), 'template_store')),
            region=region,
            match_strong=_float('SIGCARE_TEMPLATE_MATCH_STRONG', 0.85),
            match_min=_float('SIGCARE_TEMPLATE_MATCH_MIN', 0.60),
            shortlist_size=_int('SIGCARE_TEMPLATE_SHORTLIST', 3),
            nova_enabled=_bool('SIGCARE_NOVA_ENABLED', True),
            nova_model=choice.strip().lower(),
            nova_model_id=nova_model_id(choice, os.getenv('SIGCARE_NOVA_MODEL_ID')),
            nova_region=os.getenv('SIGCARE_NOVA_REGION', region).strip(),
            nova_timeout_seconds=_int('SIGCARE_NOVA_TIMEOUT_SECONDS', 60),
            review_window_days=_int('SIGCARE_REVIEW_WINDOW_DAYS', 7),
            min_reviewed=_int('SIGCARE_MIN_REVIEWED', 1),
            fast_track_reviews=_int('SIGCARE_FAST_TRACK_REVIEWS', 20),
            stale_alert_days=_int('SIGCARE_STALE_ALERT_DAYS', 14),
            alert_topic_arn=os.getenv('SIGCARE_ALERT_TOPIC_ARN', '').strip(),
            ledger_ttl_days=_int('SIGCARE_LEDGER_TTL_DAYS', 90),
            feedback_retention_days=_int('SIGCARE_FEEDBACK_RETENTION_DAYS', 365),
            feedback_enabled=_bool('SIGCARE_FEEDBACK_ENABLED'),
            ocr_similarity=_float('SIGCARE_FEEDBACK_OCR_SIMILARITY', 0.80),
            housekeeping_interval_seconds=_int('SIGCARE_HOUSEKEEPING_INTERVAL_SECONDS', 3600),
            remap_batch_size=_int('SIGCARE_REMAP_BATCH_SIZE', 10),
            relearn_mode=os.getenv('SIGCARE_TEMPLATE_RELEARN', 'monthly').strip().lower(),
            apply_learned_rules=_bool('SIGCARE_APPLY_LEARNED_RULES', True),
            learning_timezone=os.getenv('SIGCARE_LEARNING_TIMEZONE', 'Europe/London').strip(),
            learning_run_hour=_int('SIGCARE_LEARNING_RUN_HOUR', 22),
            learning_min_support=_int('SIGCARE_LEARNING_MIN_SUPPORT', 3),
            learning_min_consistency=_float('SIGCARE_LEARNING_MIN_CONSISTENCY', 0.9),
            learning_holdout=_float('SIGCARE_LEARNING_HOLDOUT', 0.2),
            learning_max_docs_per_template=_int('SIGCARE_LEARNING_MAX_DOCS_PER_TEMPLATE', 5),
            window_max_docs=_int('SIGCARE_TEMPLATE_WINDOW_MAX_DOCS', 50),
        )


@dataclass(frozen=True)
class FeedbackConfig:
    enabled: bool = False
    jwt_secret: str = field(default='', repr=False)
    token_header: str = 'ACCESS-TOKEN'
    issuer: str = ''                             # optional required "iss" claim
    max_token_lifetime_seconds: int = 600
    max_batch: int = 50

    @classmethod
    def from_env(cls) -> 'FeedbackConfig':
        return cls(
            enabled=_bool('SIGCARE_FEEDBACK_ENABLED'),
            jwt_secret=os.getenv('SIGCARE_FEEDBACK_JWT_SECRET', '').strip(),
            token_header=os.getenv('SIGCARE_FEEDBACK_TOKEN_HEADER', 'ACCESS-TOKEN').strip(),
            issuer=os.getenv('SIGCARE_FEEDBACK_JWT_ISSUER', '').strip(),
            max_token_lifetime_seconds=_int('SIGCARE_FEEDBACK_MAX_TOKEN_SECONDS', 600),
            max_batch=_int('SIGCARE_FEEDBACK_MAX_BATCH', 50),
        )
