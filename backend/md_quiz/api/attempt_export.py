from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from io import BytesIO
from unicodedata import category, normalize
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile

import markdown
from fastapi import HTTPException, Request, Response

from . import admin as shared

MAX_COUNT = 100
MAX_BYTES = 20 * 1024 * 1024
LIMIT_MESSAGE = "导出超过 100 份或 20 MB，请缩小筛选范围后重试"


class _QuestionText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.parts.append("[题图未附带]")
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag in {"p", "div", "pre", "li", "tr", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" | ")


def _question_text(value):
    parser = _QuestionText()
    parser.feed(markdown.markdown(str(value or ""), extensions=["fenced_code", "tables"]))
    parser.close()
    return "".join(parser.parts).strip()


def _text_block(value, fallback):
    text = str(value or "").strip("\r\n")
    if not text.strip():
        return fallback
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}text\n{text}\n{fence}"


def _time(value):
    seconds = max(0, shared._coerce_int_or_none(value) or 0)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}分{seconds}秒" if minutes else f"{seconds}秒"


def _process_lines(signal):
    if not signal:
        return ["未记录该题的作答过程。"]
    lines = []
    if shared._coerce_int_or_none(signal.get("edit_duration_seconds")) is not None:
        lines.append(f"- 编辑时间：{_time(signal['edit_duration_seconds'])}")
    for key, label in (("paste_events", "粘贴"), ("chunk_inputs", "大块输入"), ("tab_switches", "切屏")):
        events = signal.get(key)
        events = [event for event in events if isinstance(event, dict)] if isinstance(events, list) else []
        count = max(len(events), shared._coerce_int_or_none(signal.get("paste_count")) or 0) if key == "paste_events" else len(events)
        lines.append(f"- {label}：{count}次")
        for event in events:
            detail = (
                f"离开 {_time(event.get('duration_sec'))}" if key == "tab_switches"
                else f"+{shared._coerce_int_or_none(event.get('chars')) or 0}字"
            )
            lines.append(f"  - 第 {_time(event.get('at_sec'))}：{detail}")
    return lines


def render_markdown(detail, *, title, version):
    paper = detail["quiz_paper"]
    review = detail["review"]
    evaluation = review["evaluation"]
    lines = [
        f"# 答题详情 #{int(paper['attempt_id'])}", "",
        "## 测验", "", _text_block(title, "未知测验"), "",
        f"- 版本：{version}",
        f"- 交卷时间：{paper.get('finished_at') or '未记录'}",
        f"- 总分：{evaluation.get('score_display') or '不计分或未记录'}",
    ]
    if evaluation.get("bonus_total"):
        lines.append(f"- 附加题：{evaluation.get('bonus_scored') or 0}/{evaluation['bonus_total']}")
    lines.extend(["", "## 智能评价", "", "### 综合分析", "",
                  _text_block(evaluation.get("final_analysis"), "未生成综合分析。")])
    if evaluation.get("candidate_remark"):
        lines.extend(["", "### 候选人简评", "", _text_block(evaluation["candidate_remark"], "")])
    dimensions = [str(item) for item in evaluation.get("primary_dimensions", []) if isinstance(item, str)]
    for item in evaluation.get("paired_dimensions", []):
        if isinstance(item, dict):
            dimensions.append(f"{item.get('left', '')} {item.get('left_score', 0)} / {item.get('right', '')} {item.get('right_score', 0)}；主倾向：{item.get('winner', '')}；{item.get('description', '')}")
    for item in evaluation.get("dimension_list", []):
        if isinstance(item, dict):
            dimensions.append(f"{item.get('dimension', '')}：{item.get('score', 0)}；{item.get('meaning', '')}")
    if dimensions:
        lines.extend(["", "### 量表维度", "", _text_block("\n".join(dimensions), "")])
    lines.extend(["", "## 过程摘要", ""])
    signals_present = any(q.get("process_signal") for q in review["answers"])
    summary = detail.get("process_summary") or {}
    if signals_present or any(summary.values()):
        for key, label in (("flagged_question_count", "命中题目"), ("paste_count", "粘贴"),
                           ("chunk_input_count", "大块输入"), ("tab_switch_count", "切屏"),
                           ("unattributed_tab_switch_count", "未归属切屏")):
            lines.append(f"- {label}：{summary.get(key, 0)}")
    else:
        lines.append("未记录作答过程。")
    lines.extend(["", "## 逐题详情"])
    if not review["answers"]:
        lines.extend(["", "无可导出的逐题记录。"])
    for index, question in enumerate(review["answers"], 1):
        stem = _question_text(question.get("stem_md"))
        if question.get("has_media") and "[题图未附带]" not in stem:
            stem += "\n[题图未附带]"
        lines.extend(["", f"### 第 {index} 题", "", _text_block(stem, "未记录题干。")])
        options = question.get("options") or []
        if options:
            option_text = "\n".join(f"{option.get('key') or ''}. {_question_text(option.get('text'))}" for option in options)
            lines.extend(["", "**选项**", "", _text_block(option_text, "未记录选项。")])
        answer = ", ".join(question.get("selected_options") or []) if options else question.get("answer")
        score = question.get("score_display") or "不计分或未记录"
        if question.get("score_source") == "manual":
            score += "（人工复核）"
        lines.extend(["", "**候选人作答**", "", _text_block(answer, "未作答。"), "",
                      f"**最终得分**：{score}", "", "**作答过程**", ""])
        lines.extend(_process_lines(question.get("process_signal")))
        lines.extend(["", "**评分理由**", "", _text_block(question.get("reason"), "未记录评分理由。")])
    return ("\n".join(lines) + "\n").encode("utf-8")


def _filename_part(value, fallback, *, limit):
    text = normalize("NFC", str(value or ""))
    text = "".join("_" if char in '<>:"/\\|?*' or category(char).startswith("C") else char for char in text)
    return text.strip(" .").encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .") or fallback


def _markdown_filename(paper, evaluation):
    deleted = paper.get("candidate_deleted")
    name = "已删除候选人" if deleted else paper.get("candidate_name")
    phone = "" if deleted else str(paper.get("phone") or "").strip()
    if not deleted and not phone and paper.get("candidate_id"):
        candidate = shared.deps.get_candidate(paper["candidate_id"]) or {}
        if not candidate.get("deleted_at"):
            phone = candidate.get("phone")
    score = evaluation.get("total_score") if evaluation.get("has_score") else None
    if score is None and evaluation.get("result_mode") != "traits" and paper.get("result_mode") != "traits":
        score = paper.get("score")
    score_label = str(score) if score is not None else "无得分"
    quiz_key = _filename_part(paper.get("quiz_key"), "未知测验", limit=104)
    name = _filename_part(name, "未知姓名", limit=64)
    phone = _filename_part(phone, "无电话", limit=24)
    return f"{quiz_key}-{name}-{phone}-{score_label}.md"


def _document(request, token, *, batch_export=False):
    row = shared.deps.get_quiz_paper_by_token(token)
    if not row:
        raise HTTPException(404, "答题记录不存在")
    if str(row.get("status")) != "finished" or (batch_export and str(row.get("review_status") or "").strip()):
        raise HTTPException(409, "答题记录状态已变化，请刷新后重试")
    try:
        detail = shared._serialize_attempt_detail(token, request=request)
    except FileNotFoundError as exc:
        raise HTTPException(404, "答题记录不存在") from exc
    paper = detail.get("quiz_paper")
    if not paper or paper.get("status") != "finished" or (batch_export and paper.get("review_status")):
        raise HTTPException(409, "答题记录状态已变化，请刷新后重试")
    quiz_key = paper.get("quiz_key") or ""
    version_id = int(paper.get("quiz_version_id") or 0)
    snapshot = shared.exam_helpers.get_quiz_version_snapshot(version_id) if version_id else None
    exam = (detail.get("archive") or {}).get("exam") or {}
    title = (snapshot or {}).get("title") or exam.get("title") or quiz_key
    version_no = int((snapshot or {}).get("version_no") or 0)
    version = f"v{version_no}" if version_no else (f"版本编号 {version_id}" if version_id else "未记录")
    attempt_id = int(paper["attempt_id"])
    filename = _markdown_filename(paper, detail["review"]["evaluation"])
    return filename, render_markdown(detail, title=title, version=version), attempt_id


def _audit(request, *, scope, count, quiz_key=None, attempt_id=None):
    shared.deps.log_event(
        "attempt.export", actor="admin", quiz_key=quiz_key,
        meta={"admin_username": request.session.get("admin_username") or "admin", "scope": scope,
              "count": count, "attempt_id": attempt_id},
    )


def _attachment(content, filename, media_type, *, fallback=None):
    disposition = f'attachment; filename="{fallback or filename}"'
    if fallback:
        disposition += f"; filename*=UTF-8''{quote(filename, safe='')}"
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": disposition,
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })


def single(request: Request, token: str):
    filename, content, attempt_id = _document(request, token)
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "答题详情超过 20 MB，无法导出")
    _audit(request, scope="single", count=1, attempt_id=attempt_id)
    return _attachment(content, filename, "text/markdown; charset=utf-8", fallback=f"attempt-{attempt_id}.md")


def batch(request: Request, rows, *, scope, quiz_key):
    if not rows:
        raise HTTPException(404, "当前筛选没有判卷结束且未标记的答卷")
    if len(rows) > MAX_COUNT:
        raise HTTPException(413, LIMIT_MESSAGE)
    output = BytesIO()
    total = 0
    names = set()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for row in rows:
            filename, content, attempt_id = _document(request, row["token"], batch_export=True)
            total += len(content)
            if total > MAX_BYTES:
                raise HTTPException(413, LIMIT_MESSAGE)
            stem = filename.removesuffix(".md")
            if filename.casefold() in names:
                filename = f"{stem}-{attempt_id}.md"
                serial = 2
                while filename.casefold() in names:
                    filename = f"{stem}-{attempt_id}-{serial}.md"
                    serial += 1
            names.add(filename.casefold())
            archive.writestr(filename, content)
    if output.tell() > MAX_BYTES:
        raise HTTPException(413, LIMIT_MESSAGE)
    _audit(request, scope=scope, count=len(rows), quiz_key=quiz_key)
    timestamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    quiz_name = _filename_part(quiz_key, "quiz", limit=104)
    filename = f"{quiz_name}-{timestamp}.zip"
    fallback = None if re.fullmatch(r"[A-Za-z0-9_.-]+", filename) else f"quiz-{timestamp}.zip"
    return _attachment(output.getvalue(), filename, "application/zip", fallback=fallback)
