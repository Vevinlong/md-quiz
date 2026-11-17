from datetime import datetime, timezone

import pytest

from backend.md_quiz.storage import db
from test_fastapi_app import _build_client, _seed_exam_with_answer_time
from test_public_attempt_store import make_attempt


def setup_attempt(monkeypatch, tmp_path):
    client = _build_client(monkeypatch, tmp_path)
    _seed_exam_with_answer_time('claim-demo')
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


def test_deleted_candidate_old_link_blocked_and_new_candidate_can_start(monkeypatch, tmp_path):
    client, cid, original = setup_attempt(monkeypatch, tmp_path)
    enter(client, original)
    db.delete_candidate(cid)
    assert client.get(f'/api/public/attempt/{original}').json()['step'] == 'unavailable'
    assert client.post(f'/api/public/attempt/{original}/enter').status_code == 409
    _, new = make_attempt()
    assert enter(client, new).json()['step'] == 'quiz'
