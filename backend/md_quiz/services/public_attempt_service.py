from __future__ import annotations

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
    else:
        name = str(pending.get('name') or '').strip()
        phone = validation_helpers._normalize_phone(str(pending.get('phone') or ''))
        candidate = db.get_candidate_by_phone(phone)
        candidate_id = int((candidate or {}).get('id') or 0)
    if not name or not phone:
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
