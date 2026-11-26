from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import admin as shared
from . import attempt_export

router = APIRouter()


@router.get("/quiz-analytics")
def get_quiz_analytics_list(
    request: Request,
    q: str = "",
    page: int = 1,
):
    shared._require_admin(request)
    query = str(q or "").strip().lower()
    exams = shared.exam_helpers._list_exams()
    if query:
        exams = [
            item
            for item in exams
            if query in str(item.get("quiz_key") or "").lower()
            or query in str(item.get("title") or "").lower()
            or any(query in str(tag or "").lower() for tag in (item.get("tags") or []))
        ]
    exams.sort(key=lambda item: float(item.get("_mtime") or 0), reverse=True)
    per_page = 20
    total = len(exams)
    total_pages = max(1, (total + per_page - 1) // per_page)
    current_page = max(1, min(int(page or 1), total_pages))
    start = (current_page - 1) * per_page
    items = [shared._serialize_exam_summary(item, request) for item in exams[start : start + per_page]]
    return {
        "items": items,
        "page": current_page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "filters": {
            "q": str(q or "").strip(),
        },
    }


def _analytics_filters(
    window: str = "month",
    version_scope: str = "all",
    version_id: int = 0,
    start_date: str = "",
    end_date: str = "",
    job_description_id: int | None = Query(None, gt=0),
):
    return dict(window=window, version_scope=version_scope, version_id=version_id or None,
                start_date=start_date, end_date=end_date, job_description_id=job_description_id)


def _load_detail(quiz_key, request, filters):
    exam = shared.deps.get_quiz_definition(str(quiz_key or "").strip())
    if not exam:
        raise shared.HTTPException(status_code=404, detail="测验不存在")
    return shared._serialize_quiz_analytics_detail(exam, request=request, **filters)


@router.get("/quiz-analytics/{quiz_key}")
def get_quiz_analytics_detail(quiz_key: str, request: Request, filters=Depends(_analytics_filters)):
    shared._require_admin(request)
    return _load_detail(quiz_key, request, filters)


@router.get("/quiz-analytics/{quiz_key}/export")
def export_quiz_analytics(
    quiz_key: str,
    request: Request,
    filters=Depends(_analytics_filters),
    score_filter_score_max: int | None = Query(None, gt=0),
    score_filter_start: int | None = Query(None, ge=0),
    score_filter_end: int | None = Query(None, ge=0),
    trait_filter_combination: str = "",
):
    shared._require_admin(request)
    job_id = filters["job_description_id"]
    attempt_export.require_job(job_id)
    score_params = (score_filter_score_max, score_filter_start, score_filter_end)
    if any(value is not None for value in score_params):
        if None in score_params or score_filter_start > score_filter_end:
            raise HTTPException(400, "分数筛选范围无效")
    detail = _load_detail(quiz_key, request, filters)
    trait = trait_filter_combination.strip()
    rows = []
    for item in detail["items"]:
        if item["status"] != "finished" or item["review_status"]:
            continue
        if score_filter_score_max is not None and (
            item["score_max"] != score_filter_score_max or item["score"] is None
            or not score_filter_start <= item["score"] <= score_filter_end
        ):
            continue
        if trait and item["trait_combination"].strip() != trait:
            continue
        rows.append(item)
        if len(rows) > attempt_export.MAX_COUNT:
            break
    return attempt_export.batch(request, rows, scope="quiz-analytics", job_id=job_id, quiz_key=quiz_key)
