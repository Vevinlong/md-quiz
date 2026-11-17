from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

import psycopg2.extras

from backend.md_quiz.storage import db


def migrate_public_attempts(conn) -> None:
    from backend.md_quiz.services.validation_helpers import _normalize_phone

    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS public_attempt_claim (
                token TEXT PRIMARY KEY,
                candidate_id BIGINT NOT NULL REFERENCES candidate(id) ON DELETE CASCADE,
                quiz_key TEXT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                started_at TIMESTAMPTZ NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_public_attempt_identity
                ON public_attempt_claim(quiz_key, name, phone);
        """)
        cur.execute("""
            SELECT COALESCE(ep.token, ar.token) AS token, c.id AS candidate_id,
                   COALESCE(ep.quiz_key, ar.quiz_key) AS quiz_key,
                   COALESCE(NULLIF(qa.archive->'candidate'->>'name', ''), c.name) AS name,
                   COALESCE(NULLIF(ep.phone, ''),
                            NULLIF(qa.archive->'candidate'->>'phone', ''), c.phone) AS phone,
                   COALESCE(ep.entered_at::text, NULLIF(ar.data->'timing'->>'start_at', '')) AS started_at
              FROM quiz_paper ep
              FULL JOIN assignment_record ar ON ar.token=ep.token
              JOIN candidate c ON c.id=COALESCE(ep.candidate_id, ar.candidate_id)
              LEFT JOIN LATERAL (
                  SELECT archive FROM quiz_archive
                   WHERE token=COALESCE(ep.token, ar.token)
                   ORDER BY updated_at DESC, archive_name LIMIT 1
              ) qa ON TRUE
             WHERE c.deleted_at IS NULL
               AND (ep.source_kind='public' OR COALESCE(ar.data->'public_invite', 'null'::jsonb)
                    NOT IN ('null'::jsonb, 'false'::jsonb, '{}'::jsonb))
               AND (ep.entered_at IS NOT NULL OR NULLIF(ar.data->'timing'->>'start_at', '') IS NOT NULL
                    OR ep.status::text IN ('in_quiz', 'grading', 'finished')
                    OR ar.status IN ('in_quiz', 'grading', 'graded', 'finished'))
        """)
        rows = cur.fetchall()
        for row in rows:
            name = str(row['name'] or '').strip()
            phone = _normalize_phone(str(row['phone'] or ''))
            if not name or not phone or not row['quiz_key'] or not row['started_at']:
                raise ValueError(f"Public attempt migration missing identity/timing: token={row['token']}")
            cur.execute("""
                INSERT INTO public_attempt_claim(token, candidate_id, quiz_key, name, phone, started_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (token) DO NOTHING
            """, (row['token'], row['candidate_id'], row['quiz_key'], name, phone, row['started_at']))
        if rows:
            cur.execute("SELECT COUNT(*) AS count FROM public_attempt_claim WHERE token=ANY(%s)",
                        ([row['token'] for row in rows],))
            if cur.fetchone()['count'] != len(rows):
                raise RuntimeError('Public attempt migration coverage mismatch')
        db.logger.info('Public attempt migration verified: %s historical records', len(rows))


def identity_lock(cur, quiz_key: str, name: str, phone: str) -> None:
    identity = json.dumps([quiz_key, name, phone], ensure_ascii=False).encode()
    key = int.from_bytes(hashlib.sha256(identity).digest()[:8], 'big', signed=True)
    cur.execute('SELECT pg_advisory_xact_lock(%s)', (key,))


def _claims(cur, quiz_key: str, name: str, phone: str) -> list[dict[str, Any]]:
    cur.execute("""
        SELECT pc.*, ar.data AS assignment, ep.status::text AS paper_status, ep.finished_at
          FROM public_attempt_claim pc
          JOIN candidate c ON c.id=pc.candidate_id AND c.deleted_at IS NULL
          LEFT JOIN assignment_record ar ON ar.token=pc.token
          LEFT JOIN quiz_paper ep ON ep.token=pc.token
         WHERE pc.quiz_key=%s AND pc.name=%s AND pc.phone=%s
         ORDER BY pc.started_at, pc.token
    """, (quiz_key, name, phone))
    return list(cur.fetchall())


def _ended(claim: dict[str, Any], now: datetime) -> bool:
    assignment = claim.get('assignment') or {}
    if claim.get('finished_at') or claim.get('paper_status') in {'grading', 'finished', 'expired'}:
        return True
    if not assignment or assignment.get('grading') or assignment.get('status') in {'grading', 'graded', 'finished', 'expired'}:
        return True
    if (assignment.get('timing') or {}).get('end_at'):
        return True
    limit = int(assignment.get('time_limit_seconds') or 0)
    return not assignment.get('ignore_timing') and limit > 0 and (
        now - claim['started_at']).total_seconds() >= limit


def _decision(claims, *, token: str, candidate_id: int, now: datetime) -> dict[str, str]:
    if not claims:
        return {'action': 'allowed'}
    if any(_ended(claim, now) for claim in claims):
        return {'action': 'blocked'}
    first = claims[0]
    if first['candidate_id'] != candidate_id:
        return {'action': 'blocked'}
    if first['token'] == token:
        return {'action': 'continue', 'token': token}
    return {'action': 'redirect', 'token': first['token']}


def check_identity(*, quiz_key: str, name: str, phone: str, candidate_id: int, token: str) -> dict[str, str]:
    with db.conn_scope() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            return _decision(_claims(cur, quiz_key, name, phone), token=token,
                             candidate_id=candidate_id, now=datetime.now(timezone.utc))


def identity_snapshot(token: str) -> dict | None:
    with db.conn_scope() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT name, phone FROM public_attempt_claim WHERE token=%s', (token,))
            return cur.fetchone()


def start_attempt(token: str, *, session_id: str, time_limit_seconds: int) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    with db.conn_scope() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute('SELECT data FROM assignment_record WHERE token=%s FOR UPDATE', (token,))
            row = cur.fetchone()
            if not row:
                raise FileNotFoundError(token)
            assignment = row['data']
            if not assignment.get('public_invite'):
                raise ValueError('Public attempt required')
            cur.execute('SELECT id, name, phone FROM candidate WHERE id=%s AND deleted_at IS NULL FOR UPDATE',
                        (int(assignment.get('candidate_id') or 0),))
            candidate = cur.fetchone()
            if not candidate or not (assignment.get('sms_verify') or {}).get('verified'):
                return {'action': 'blocked'}
            from backend.md_quiz.services.validation_helpers import _normalize_phone
            name, phone = candidate['name'].strip(), _normalize_phone(candidate['phone'])
            cur.execute('SELECT name, phone FROM public_attempt_claim WHERE token=%s', (token,))
            snapshot = cur.fetchone()
            if snapshot:
                name, phone = snapshot['name'], snapshot['phone']
            if _normalize_phone(str(assignment['sms_verify'].get('phone') or '')) != phone:
                return {'action': 'blocked'}
            identity_lock(cur, assignment['quiz_key'], name, phone)
            now = datetime.now(timezone.utc)
            decision = _decision(_claims(cur, assignment['quiz_key'], name, phone), token=token,
                                 candidate_id=candidate['id'], now=now)
            if decision['action'] != 'allowed':
                return decision
            if assignment.get('grading') or assignment.get('status') in {'grading', 'graded', 'expired'}:
                return {'action': 'blocked'}
            # 没有资格记录却已经开卷时不能重置计时，说明迁移或数据状态不完整。
            if (assignment.get('timing') or {}).get('start_at'):
                raise RuntimeError('Started public attempt missing claim')
            cur.execute("""INSERT INTO public_attempt_claim(token, candidate_id, quiz_key, name, phone, started_at)
                           VALUES (%s, %s, %s, %s, %s, %s)""",
                        (token, candidate['id'], assignment['quiz_key'], name, phone, now))
            assignment.setdefault('timing', {})['start_at'] = now.isoformat()
            flow = assignment.setdefault('question_flow', {})
            flow.update(current_index=0, current_started_at=now.isoformat())
            if session_id:
                flow.update(active_session_id=session_id, last_session_seen_at=now.isoformat())
            assignment.update(status='in_quiz', status_updated_at=now.isoformat(),
                              time_limit_seconds=time_limit_seconds)
            cur.execute("""UPDATE quiz_paper SET entered_at=%s, status='in_quiz', updated_at=NOW()
                           WHERE token=%s AND candidate_id=%s""", (now, token, candidate['id']))
            if cur.rowcount != 1:
                raise RuntimeError('Public attempt missing quiz paper')
            cur.execute("""UPDATE assignment_record SET status='in_quiz', data=%s, updated_at=NOW()
                           WHERE token=%s""", (db._json_param(assignment), token))
            return {'action': 'started', 'token': token}
