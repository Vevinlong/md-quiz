from datetime import datetime, timedelta, timezone

import pytest

from backend.md_quiz.storage import db
from test_fastapi_app import _admin_login, _build_client, _seed_exam_with_answer_time
from test_public_attempt_store import make_attempt


def setup_attempt(monkeypatch, tmp_path, *, exam_mode='linear'):
    client = _build_client(monkeypatch, tmp_path)
    _seed_exam_with_answer_time('claim-demo', exam_mode=exam_mode)
    cid, token = make_attempt()
    return client, cid, token


def enter(client, token):
    response = client.post(f'/api/public/attempt/{token}/enter', headers={'X-Public-Session-Id': 'claim-session'})
    assert response.status_code == 200, response.text
    return response


def test_public_close_and_reenter_keeps_saved_answer_and_timer(monkeypatch, tmp_path):
    client, _, token = setup_attempt(monkeypatch, tmp_path)
    first = enter(client, token).json()
    saved = client.post(f'/api/public/answers/{token}', json={
        'question_id': 'Q1', 'answer': 'A', 'session_id': 'claim-session',
    })
    assert saved.status_code == 200
    restored = client.get(f'/api/public/attempt/{token}', headers={'X-Public-Session-Id': 'claim-session'}).json()
    assert restored['step'] == 'quiz'
    assert restored['assignment']['answers']['Q1'] == 'A'
    assert enter(client, token).json()['quiz']['entered_at'] == first['quiz']['entered_at']


def test_new_public_link_resumes_original_and_sets_cookie(monkeypatch, tmp_path):
    client, cid, original = setup_attempt(monkeypatch, tmp_path)
    enter(client, original)
    _, new = make_attempt(candidate_id=cid)
    response = client.get(f'/api/public/attempt/{new}')
    assert response.json()['redirect'] == f'/quiz/{original}'
    assert client.cookies.get('public_invite_public-demo') == original
    assert enter(client, new).json()['redirect'] == f'/quiz/{original}'
    blocked_save = client.post(f'/api/public/answers/{new}', json={'question_id': 'Q1', 'answer': 'A'})
    assert blocked_save.status_code == 409
    assert blocked_save.json()['detail']['code'] == 'public_attempt_already_taken'


@pytest.mark.parametrize('endpoint', ['resume/skip', 'resume/use-existing', 'resume/upload'])
def test_resume_paths_return_to_existing_public_attempt(monkeypatch, tmp_path, endpoint):
    client, cid, original = setup_attempt(monkeypatch, tmp_path)
    enter(client, original)
    _, new = make_attempt(candidate_id=cid)
    if endpoint == 'resume/upload':
        response = client.post(f'/api/public/{endpoint}?token={new}', files={'file': ('test.pdf', b'test', 'application/pdf')})
    else:
        response = client.post(f'/api/public/{endpoint}', json={'token': new})
    assert response.status_code == 200
    assert response.json()['redirect'] == f'/quiz/{original}'


@pytest.mark.parametrize('leave_blank', [False, True])
def test_full_quiz_status_check_collects_unfinished_attempt(monkeypatch, tmp_path, leave_blank):
    client, _, token = setup_attempt(monkeypatch, tmp_path, exam_mode='full')
    assert enter(client, token).json()['quiz']['exam_mode'] == 'full'
    if not leave_blank:
        saved = client.post(f'/api/public/answers/{token}', json={
            'question_id': 'Q1', 'answer': 'A', 'session_id': 'claim-session',
        })
        assert saved.status_code == 200
    assignment = db.get_assignment_record(token)
    elapsed = timedelta(seconds=assignment['time_limit_seconds'] + 1)
    assignment['timing']['start_at'] = (datetime.now(timezone.utc) - elapsed).isoformat()
    db.save_assignment_record(token, assignment)

    response = client.get(f'/api/public/attempt/{token}')
    assert response.status_code == 200
    assert response.json()['step'] == 'done'
    collected = db.get_assignment_record(token)
    assert collected['timing']['end_at']
    assert collected['grading']
    assert collected['answers'] == ({} if leave_blank else {'Q1': 'A'})


def test_completed_empty_public_attempt_blocks_new_attempt(monkeypatch, tmp_path):
    client, cid, original = setup_attempt(monkeypatch, tmp_path)
    enter(client, original)
    assignment = db.get_assignment_record(original)
    assignment.update(status='graded', grading={'status': 'done'})
    assignment['timing']['end_at'] = datetime.now(timezone.utc).isoformat()
    db.save_assignment_record(original, assignment)
    _, new = make_attempt(candidate_id=cid)
    assert client.get(f'/api/public/attempt/{new}').json()['step'] == 'unavailable'
    assert client.post(f'/api/public/attempt/{new}/enter').status_code == 409
    assert client.post(f'/api/public/submit/{new}').status_code == 409
    assert client.get(f'/api/public/attempt/{original}').json()['step'] == 'done'


def test_sms_verified_new_link_resumes_before_resume_upload(monkeypatch, tmp_path):
    client, cid, original = setup_attempt(monkeypatch, tmp_path)
    enter(client, original)
    _, new = make_attempt(candidate_id=cid)
    assignment = db.get_assignment_record(new)
    assignment.update(candidate_id=0, status='invited')
    db.save_assignment_record(new, assignment)
    response = client.post('/api/public/verify', json={
        'token': new, 'name': '资格测试', 'phone': '13900000981',
    })
    assert response.status_code == 200
    assert response.json()['redirect'] == f'/quiz/{original}'


def test_verified_sms_cannot_be_reused_for_another_phone(monkeypatch, tmp_path):
    client, _, token = setup_attempt(monkeypatch, tmp_path)
    assignment = db.get_assignment_record(token)
    assignment.update(candidate_id=0, status='invited')
    db.save_assignment_record(token, assignment)
    response = client.post('/api/public/verify', json={
        'token': token, 'name': '其他测试', 'phone': '13900000982',
    })
    assert response.status_code == 400
    assert db.get_assignment_record(token).get('pending_profile') is None


def test_public_start_requires_sms_for_bound_candidate_phone(monkeypatch, tmp_path):
    client, _, token = setup_attempt(monkeypatch, tmp_path)
    assignment = db.get_assignment_record(token)
    assignment['sms_verify']['phone'] = '13900000982'
    db.save_assignment_record(token, assignment)
    assert client.post(f'/api/public/attempt/{token}/enter').status_code == 409
    assert client.get(f'/api/public/attempt/{token}').json()['step'] == 'unavailable'
    assert not db.get_assignment_record(token)['timing']['start_at']


def test_started_public_record_without_migrated_claim_fails_closed(monkeypatch, tmp_path):
    client, _, token = setup_attempt(monkeypatch, tmp_path)
    assignment = db.get_assignment_record(token)
    assignment['timing']['start_at'] = datetime.now(timezone.utc).isoformat()
    db.save_assignment_record(token, assignment)
    assert client.get(f'/api/public/attempt/{token}').json()['step'] == 'unavailable'
    assert client.post(f'/api/public/attempt/{token}/enter').status_code == 409


def test_deleted_candidate_old_link_blocked_and_new_candidate_can_start(monkeypatch, tmp_path):
    client, cid, original = setup_attempt(monkeypatch, tmp_path)
    enter(client, original)
    db.delete_candidate(cid)
    assert client.get(f'/api/public/attempt/{original}').json()['step'] == 'unavailable'
    assert client.post(f'/api/public/attempt/{original}/enter').status_code == 409
    _, new = make_attempt()
    assert enter(client, new).json()['step'] == 'quiz'


def test_public_questions_only_returned_after_start(monkeypatch, tmp_path):
    client, _, token = setup_attempt(monkeypatch, tmp_path)
    ready = client.get(f'/api/public/attempt/{token}').json()
    assert ready['step'] == 'quiz'
    assert ready['quiz']['spec']['questions'] == []
    assert ready['quiz']['stats']['total_questions'] == 3
    assignment = db.get_assignment_record(token)
    assignment['sms_verify']['verified'] = False
    db.save_assignment_record(token, assignment)
    verify = client.get(f'/api/public/attempt/{token}').json()
    assert verify['step'] == 'verify'
    assert verify['quiz']['spec']['questions'] == []
    assignment['sms_verify']['verified'] = True
    assignment['status'] = 'resume_pending'
    db.save_assignment_record(token, assignment)
    resume = client.get(f'/api/public/attempt/{token}').json()
    assert resume['step'] == 'resume'
    assert resume['quiz']['spec']['questions'] == []
    assignment['status'] = 'verified'
    db.save_assignment_record(token, assignment)
    assert len(enter(client, token).json()['quiz']['spec']['questions']) == 3
    assignment = db.get_assignment_record(token)
    assignment.update(status='graded', grading={'status': 'done'})
    db.save_assignment_record(token, assignment)
    done = client.get(f'/api/public/attempt/{token}').json()
    assert done['step'] == 'done'
    assert done['quiz']['spec']['questions'] == []


def test_question_assets_require_active_attempt_but_display_images_remain_public(monkeypatch, tmp_path):
    client, _, token = setup_attempt(monkeypatch, tmp_path)
    version = db.get_quiz_definition('claim-demo')['current_version_id']
    assets = {'assets/question.png': (b'question-image', 'image/png'),
              'assets/welcome.png': (b'welcome-image', 'image/png')}
    db.replace_quiz_assets('claim-demo', assets)
    db.replace_quiz_version_assets(version, assets)
    prefix = f'/quizzes/versions/{version}/assets/'
    with db.conn_scope() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE quiz_version SET public_spec=jsonb_set(public_spec, '{welcome_image}', %s) WHERE id=%s",
                        (db._json_param(prefix+'assets/welcome.png'), version))
    assert client.get(prefix+'assets/welcome.png').status_code == 200
    assert client.get(prefix+'assets/question.png').status_code == 403
    assert client.get('/quizzes/claim-demo/assets/assets/question.png').status_code == 403
    enter(client, token)
    image = client.get(prefix+'assets/question.png')
    assert image.status_code == 200
    assert image.content == b'question-image'
    assert image.headers['cache-control'] == 'private, no-store'
    assert client.get('/quizzes/claim-demo/assets/assets/question.png').status_code == 200
    assignment = db.get_assignment_record(token)
    assignment.update(status='graded', grading={'status': 'done'})
    db.save_assignment_record(token, assignment)
    assert client.get(prefix+'assets/question.png').status_code == 403
    _admin_login(client)
    assert client.get(prefix+'assets/question.png').status_code == 200
