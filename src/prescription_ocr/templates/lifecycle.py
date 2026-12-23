"""Template lifecycle rules.

A new template (and every corrected version learned for an active template) opens a
review window that lasts 7 days or 20 feedbacks, whichever comes first (strict: the
7-day end also needs at least 1 feedback). During the window:

    every feedback is collected (approvals and corrections, on any version of the template)
    every feedback retrains the template at once from ALL feedback collected so far in the
        window, once at least one of them has a correction; a retrained version replaces
        the previous one (superseded) and the window carries on - it does not restart
    outputs stay flagged for review

When the window ends (and the last retraining has finished) the latest version becomes
active and outputs are no longer flagged.

    active      --(change requested)--> suspect      (relearned from the queued corrections;
                                                      the relearned version opens a new window)

Feedback that arrives after a window ended is stored for the dataset only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

PROVISIONAL, ACTIVE, SUSPECT, SUPERSEDED = 'provisional', 'active', 'suspect', 'superseded'
FLAGGED_STATUSES = {PROVISIONAL, SUSPECT, SUPERSEDED}
# A template's latest version may be superseded while its corrected version is being
# learned; it is still used for matching (so no duplicate template is created) and
# its outputs are flagged.
USABLE_STATUSES = (ACTIVE, PROVISIONAL, SUSPECT, SUPERSEDED)

# Effect of one feedback record on its template
EFFECT_COUNTED = 'counted'                # approval collected in the review window
EFFECT_COLLECTED = 'correction_collected'  # correction collected in the review window; retraining runs
EFFECT_REMAP = 'remap_requested'          # correction on an active template; a corrected version is learned
EFFECT_RECORDED = 'recorded'              # stored for audit and the dataset, no lifecycle change
EFFECT_STALE = 'stale_version'            # feedback is for a version that was already replaced
EFFECT_NO_TEMPLATE = 'no_template'        # extraction ran without the template repository


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp must include a timezone, e.g. 2026-11-27T10:42:00Z')
    return dt.astimezone(timezone.utc)


def window_closed_by(window: dict | None, now: datetime, cfg) -> str | None:
    """'fast_track' (20 feedbacks) or 'review_window' (7 days and at least 1 feedback) once a
    review window has ended; None while it is still open."""
    if not window:
        return None
    if window.get('state') == 'closed':
        return window.get('closed_by') or 'closed'
    count = int(window.get('feedback') or 0)
    if count >= cfg.fast_track_reviews:
        return 'fast_track'
    if count >= cfg.min_reviewed and \
            now >= parse_iso(window['started_at']) + timedelta(days=cfg.review_window_days):
        return 'review_window'
    return None


def window_open(window: dict | None, now: datetime, cfg) -> bool:
    return bool(window) and window.get('state') == 'open' and window_closed_by(window, now, cfg) is None


def retrain_pending(window: dict | None) -> bool:
    return bool(window) and int(window.get('retrain_requested') or 0) > int(window.get('retrain_done') or 0)


def promotion_route(template: dict, window: dict | None, now: datetime, cfg) -> str | None:
    """'fast_track' or 'review_window' when a provisional template may become active:
    its review window has ended and the retraining on the window's feedback has finished."""
    if template.get('status') != PROVISIONAL or not window or window.get('state') != 'open':
        return None
    if int(window.get('version') or 0) > int(template.get('version') or 0) or retrain_pending(window):
        return None
    return window_closed_by(window, now, cfg)


def decide_effect(status: str | None, template_change: bool, in_window: bool = False) -> tuple[str, str | None]:
    """(effect, new status or None) for feedback on a template version in `status`."""
    if status is None:
        return EFFECT_NO_TEMPLATE, None
    if in_window:
        return (EFFECT_COLLECTED if template_change else EFFECT_COUNTED), None
    if status == SUPERSEDED:
        return EFFECT_STALE, None
    if not template_change:
        return EFFECT_RECORDED, None
    if status == ACTIVE:
        return EFFECT_REMAP, SUSPECT
    return EFFECT_RECORDED, None          # suspect (relearning queued) or a review window that ended


def _retraining_note(window: dict) -> str:
    """Where retraining on the window's corrections stands, for the review alert."""
    if window.get('retrain_failed'):
        return 'retraining on the corrections failed; the template stays under review until it is fixed'
    if retrain_pending(window):
        if int(window.get('retrain_attempts') or 0):
            return 'retraining on the corrections is being retried'
        return 'retraining on the corrections is in progress'
    if not window.get('last_retrain_at'):
        return 'retraining on the corrections is in progress'
    when = parse_iso(window['last_retrain_at']).strftime('%d %b %Y %H:%M UTC')
    result = (window.get('last_retrain') or {}).get('status')
    if result == 'retrained' and window.get('current_version'):
        return f"retraining completed {when}, template updated to version {window['current_version']}"
    if result == 'unchanged':
        return f'retraining completed {when}, the corrections confirmed the template'
    return f'retraining completed {when}'


def review_reason(template: dict, cfg, window: dict | None = None, now: datetime | None = None) -> str | None:
    status = template.get('status')
    if status in (PROVISIONAL, SUPERSEDED) and window and window.get('state') == 'open':
        count, corrections = int(window.get('feedback') or 0), int(window.get('corrections') or 0)
        first = 'New template' if int(window.get('window_no') or 1) == 1 else 'Corrected template'
        ended = window_closed_by(window, now or now_utc(), cfg)
        if ended:
            # The feedback target is met; only the retraining on it holds the template back.
            done = (f'{count} of {cfg.fast_track_reviews} feedbacks' if ended == 'fast_track'
                    else f'{cfg.review_window_days} days, {count} feedback(s)')
            reason = f'{first}: review complete ({done}, {corrections} with corrections); '
            if retrain_pending(window) or window.get('retrain_failed'):
                note = _retraining_note(window)
                return reason + (note if window.get('retrain_failed')
                                 else f'{note}, the template becomes active when it completes')
            return reason + f'{_retraining_note(window)}; the template becomes active at the next check'
        reason = (f'{first}: outputs are reviewed for {cfg.review_window_days} days or '
                  f'{cfg.fast_track_reviews} feedbacks, whichever comes first (at least {cfg.min_reviewed} '
                  f'needed); {count} feedback(s) so far')
        if corrections:
            reason += f', {corrections} with corrections; {_retraining_note(window)}'
        return reason
    if status == PROVISIONAL:
        return (f'New template: outputs are reviewed for {cfg.review_window_days} days or '
                f'{cfg.fast_track_reviews} feedbacks, whichever comes first (at least {cfg.min_reviewed} needed)')
    if status == SUSPECT:
        return 'The form template had a correction requested; outputs are reviewed until it is relearned'
    if status == SUPERSEDED:
        return 'The form template was corrected; outputs are reviewed until the corrected version is learned'
    return None
