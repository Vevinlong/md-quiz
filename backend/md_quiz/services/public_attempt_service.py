from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import HTTPException

from backend.md_quiz.services import validation_helpers
from backend.md_quiz.storage import db, public_attempt_store

REPEAT_CODE = 'public_attempt_already_taken'
REPEAT_MESSAGE = '你已参加过本测验，无法重复作答。如需重测，请联系管理员。'


def decision(assignment: dict) -> dict[str, str]:
    if not assignment.get('public_invite'):
        return {'action': 'allowed'}
    if not (assignment.get('sms_verify') or {}).get('verified'):
        return {'action': 'unverified'}
    candidate_id = int(assignment.get('candidate_id') or 0)
    pending = assignment.get('pending_profile') or {}
    if candidate_id:
        candidate = db.get_candidate(candidate_id)
        if not candidate or candidate.get('deleted_at'):
            return {'action': 'blocked'}
        name, phone = candidate['name'].strip(), validation_helpers._normalize_phone(candidate['phone'])
        snapshot = public_attempt_store.identity_snapshot(assignment['token'])
        if snapshot:
            name, phone = snapshot['name'], snapshot['phone']
        elif (assignment.get('timing') or {}).get('start_at'):
            return {'action': 'blocked'}
    else:
        name = str(pending.get('name') or '').strip()
        phone = validation_helpers._normalize_phone(str(pending.get('phone') or ''))
        candidate = db.get_candidate_by_phone(phone)
        candidate_id = int((candidate or {}).get('id') or 0)
    if not name or not phone:
        return {'action': 'unverified'}
    verified_phone = validation_helpers._normalize_phone(str(assignment['sms_verify'].get('phone') or ''))
    if verified_phone != phone:
        return {'action': 'unverified'}
    return public_attempt_store.check_identity(
        quiz_key=assignment['quiz_key'], name=name, phone=phone,
        candidate_id=candidate_id, token=assignment['token'],
    )


def unavailable(token: str) -> dict:
    return {'token': token, 'step': 'unavailable', 'assignment': {},
            'unavailable': {'code': REPEAT_CODE, 'title': '无法重复作答', 'message': REPEAT_MESSAGE}}


def redirect_result(result: dict) -> dict:
    return {'ok': True, 'redirect': f"/quiz/{result['token']}"}


def check_flow(assignment: dict) -> dict | None:
    result = decision(assignment)
    if result['action'] == 'blocked':
        db.logger.info('Public repeat blocked: token=%s', assignment['token'])
        raise HTTPException(409, detail={'code': REPEAT_CODE, 'message': REPEAT_MESSAGE})
    if result['action'] == 'redirect':
        db.logger.info('Public attempt resumed: token=%s target=%s', assignment['token'], result['token'])
        return redirect_result(result)
    return None


def require_write_access(assignment: dict, *, started: bool = True) -> None:
    if not assignment.get('public_invite'):
        return
    result = decision(assignment)
    if result['action'] == 'unverified':
        raise HTTPException(400, detail='请先完成身份验证')
    if result['action'] not in {'allowed', 'continue'} or (started and result['action'] != 'continue'):
        raise HTTPException(409, detail={'code': REPEAT_CODE, 'message': REPEAT_MESSAGE})


def grant_asset_session(request, payload: dict) -> None:
    if payload.get('step') == 'quiz' and (payload.get('quiz') or {}).get('entered_at'):
        tokens = request.session.get('quiz_asset_tokens') or []
        token = payload['token']
        request.session['quiz_asset_tokens'] = [t for t in tokens if t != token][-7:] + [token]


def asset_access_allowed(request, *, snapshot: dict, relpath: str, version_id: int | None = None) -> bool:
    if request.session.get('admin_logged_in'):
        return True
    spec = snapshot.get('public_spec') or {}
    quiz_key = snapshot.get('quiz_key') or ''
    prefix = f'/quizzes/versions/{version_id}/assets/' if version_id else f'/quizzes/{quiz_key}/assets/'
    aliases = {prefix + relpath, prefix.replace('/quizzes/', '/exams/', 1) + relpath,
               './' + relpath, relpath}
    if any(urlsplit(str(spec.get(key) or '')).path in aliases for key in ('welcome_image', 'end_image')):
        return True
    for token in request.session.get('quiz_asset_tokens') or []:
        assignment = db.get_assignment_record(token) or {}
        if assignment.get('quiz_key') != quiz_key:
            continue
        if version_id and int(assignment.get('quiz_version_id') or 0) != version_id:
            continue
        timing = assignment.get('timing') or {}
        if not timing.get('start_at') or timing.get('end_at') or assignment.get('grading'):
            continue
        if validation_helpers._require_phone_verification(assignment) and not (
            assignment.get('sms_verify') or {}).get('verified'):
            continue
        limit = int(assignment.get('time_limit_seconds') or 0)
        start = datetime.fromisoformat(timing['start_at'])
        if not assignment.get('ignore_timing') and limit > 0 and (
            datetime.now(timezone.utc)-start).total_seconds() >= limit:
            continue
        if decision(assignment)['action'] in {'allowed', 'continue'}:
            return True
    return False
