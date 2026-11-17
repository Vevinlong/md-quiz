from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from backend.md_quiz.services.assignment_service import create_assignment
from backend.md_quiz.storage import db, public_attempt_store as store


def make_attempt(*, candidate_id=None, name='资格测试', phone='13900000981', quiz_key='claim-demo', public=True):
    cid = candidate_id or db.create_candidate(name, phone)
    version = (db.get_quiz_definition(quiz_key) or {}).get('current_version_id')
    token = create_assignment(quiz_key, cid, 'http://testserver', phone=phone,
                              require_phone_verification=public, quiz_version_id=version)['token']
    assignment = db.get_assignment_record(token)
    assignment.update(status='verified', sms_verify={'verified': True, 'phone': phone})
    if public:
        assignment['public_invite'] = {'token': 'public-demo', 'quiz_key': quiz_key}
    db.save_assignment_record(token, assignment)
    db.create_quiz_paper(candidate_id=cid, phone=phone, quiz_key=quiz_key,
                         token=token, source_kind='public' if public else 'direct', status='verified')
    return cid, token


def start(token):
    return store.start_attempt(token, session_id='test-session', time_limit_seconds=2700)


def check(cid, token, *, name='资格测试', phone='13900000981', quiz_key='claim-demo'):
    return store.check_identity(quiz_key=quiz_key, name=name, phone=phone, candidate_id=cid, token=token)


def test_one_public_start_and_continue_without_reset():
    cid, first = make_attempt()
    _, second = make_attempt(candidate_id=cid)
    assert start(first)['action'] == 'started'
    before = db.get_assignment_record(first)['timing']['start_at']
    assert start(first)['action'] == 'continue'
    assert start(second) == {'action': 'redirect', 'token': first}
    assert check(cid, second) == {'action': 'redirect', 'token': first}
    assert db.get_assignment_record(first)['timing']['start_at'] == before
    assert not db.get_assignment_record(second)['timing']['start_at']


def test_concurrent_starts_only_claim_once():
    cid, first = make_attempt()
    tokens = [first] + [make_attempt(candidate_id=cid)[1] for _ in range(3)]
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(start, tokens))
    assert sum(r['action'] == 'started' for r in results) == 1
    assert sum(bool(db.get_assignment_record(t)['timing']['start_at']) for t in tokens) == 1


def test_identity_lock_covers_distinct_legacy_candidates_with_equivalent_phone():
    _, first = make_attempt()
    _, second = make_attempt(phone='+86 13900000981')
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(start, [first, second]))
    assert sum(r['action'] == 'started' for r in results) == 1


def test_direct_history_does_not_consume_public_qualification():
    cid, direct = make_attempt(public=False)
    assignment = db.get_assignment_record(direct)
    assignment.update(status='graded', grading={'status': 'done'})
    db.save_assignment_record(direct, assignment)
    _, public = make_attempt(candidate_id=cid)
    assert start(public)['action'] == 'started'


@pytest.mark.parametrize('finished', [False, True])
def test_empty_timeout_or_submitted_blocks_retry(finished):
    cid, first = make_attempt()
    _, second = make_attempt(candidate_id=cid)
    start(first)
    if finished:
        assignment = db.get_assignment_record(first)
        assignment.update(status='graded', grading={'status': 'done'})
        db.save_assignment_record(first, assignment)
    else:
        with db.conn_scope() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE public_attempt_claim SET started_at=NOW()-INTERVAL '46 minutes'")
    assert start(second)['action'] == 'blocked'
    assert check(cid, second)['action'] == 'blocked'


def test_finished_paper_blocks_retry_even_if_assignment_state_is_stale():
    cid, first = make_attempt()
    _, second = make_attempt(candidate_id=cid)
    start(first)
    db.update_quiz_paper_result(first, status='finished', score=0,
                                finished_at=datetime.now(timezone.utc))
    assert start(second)['action'] == 'blocked'


def test_same_name_different_phone_and_different_quiz_allowed():
    cid, first = make_attempt()
    start(first)
    _, other_phone = make_attempt(phone='13900000982')
    _, other_quiz = make_attempt(candidate_id=cid, quiz_key='claim-other')
    assert start(other_phone)['action'] == 'started'
    assert start(other_quiz)['action'] == 'started'


def test_candidate_delete_releases_but_paper_delete_does_not():
    cid, first = make_attempt()
    start(first)
    db.delete_quiz_paper_by_token(first)
    _, second = make_attempt(candidate_id=cid)
    # 缺少答卷并不获得新资格，仍只能回到原来的 token。
    assert start(second)['action'] == 'redirect'
    db.delete_candidate(cid)
    new_cid, third = make_attempt()
    assert new_cid != cid
    assert start(third)['action'] == 'started'
    assert start(second)['action'] == 'blocked'


def test_start_failure_rolls_back_claim_and_timing():
    _, token = make_attempt()
    db.delete_quiz_paper_by_token(token)
    with pytest.raises(RuntimeError, match='missing quiz paper'):
        start(token)
    assert not db.get_assignment_record(token)['timing']['start_at']
    with db.conn_scope() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT COUNT(*) FROM public_attempt_claim')
            assert cur.fetchone()[0] == 0


def test_started_attempt_uses_identity_snapshot_after_profile_edit():
    cid, token = make_attempt()
    start(token)
    before = db.get_assignment_record(token)['timing']['start_at']
    db.update_candidate(cid, name='资料修改', phone='13900000982')
    assert start(token)['action'] == 'continue'
    assert db.get_assignment_record(token)['timing']['start_at'] == before


def test_history_backfill_preserves_duplicates_and_excludes_direct_and_unstarted():
    cid, first = make_attempt()
    _, second = make_attempt(candidate_id=cid)
    make_attempt(candidate_id=cid)
    _, direct = make_attempt(candidate_id=cid, public=False)
    now = datetime.now(timezone.utc)
    for i, token in enumerate([first, second, direct]):
        assignment = db.get_assignment_record(token)
        assignment['timing']['start_at'] = (now-timedelta(seconds=100-i)).isoformat()
        assignment['status'] = 'in_quiz'
        db.save_assignment_record(token, assignment)
    for _ in range(2):
        with db.conn_scope() as conn:
            store.migrate_public_attempts(conn)
    with db.conn_scope() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT token FROM public_attempt_claim ORDER BY started_at')
            assert [row[0] for row in cur.fetchall()] == [first, second]
    assert start(second) == {'action': 'redirect', 'token': first}


def test_incomplete_history_migration_rolls_back():
    _, token = make_attempt()
    assignment = db.get_assignment_record(token)
    assignment['status'] = 'graded'
    db.save_assignment_record(token, assignment)
    with pytest.raises(ValueError, match='missing identity/timing'):
        with db.conn_scope() as conn:
            store.migrate_public_attempts(conn)


def test_versioned_backfill_failure_keeps_version_and_can_retry():
    cid, valid = make_attempt()
    assignment = db.get_assignment_record(valid)
    assignment['timing']['start_at'] = datetime.now(timezone.utc).isoformat()
    db.save_assignment_record(valid, assignment)
    _, invalid = make_attempt(candidate_id=cid)
    assignment = db.get_assignment_record(invalid)
    assignment['status'] = 'graded'
    db.save_assignment_record(invalid, assignment)
    db._set_schema_version(2)
    with pytest.raises(ValueError, match='missing identity/timing'):
        db._run_migrations()
    assert db._get_schema_version() == 2
    with db.conn_scope() as conn:
        with conn.cursor() as cur:
            cur.execute('SELECT COUNT(*) FROM public_attempt_claim')
            assert cur.fetchone()[0] == 0
    assignment['status'] = 'verified'
    db.save_assignment_record(invalid, assignment)
    db._run_migrations()
    assert db._get_schema_version() == 3
    assert check(cid, invalid) == {'action': 'redirect', 'token': valid}
