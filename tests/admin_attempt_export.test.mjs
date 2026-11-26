import assert from "node:assert/strict";
import test from "node:test";

import { createAdminApiModule } from "../static/admin/modules/api.js";
import { createAdminAssignmentsModule } from "../static/admin/modules/pages/assignments.js";
import { createAdminQuizAnalyticsModule } from "../static/admin/modules/pages/quiz-analytics.js";

function captureDownload() {
  return {
    downloadAttemptAttachment(url) { return new URL(url, "http://localhost"); },
    showNotice(message) { return message; },
  };
}

test("assignment export uses the active filters without pagination or handling state", () => {
  const ctx = {
    ...createAdminAssignmentsModule(), ...captureDownload(),
    filters: { assignments: { q: "test", status: "finished", handled: "handled", quiz_key: "demo", start_from: "2026-11-20", end_to: "2026-11-26" } },
    reloadAssignmentsFromFirstPage() { return this.assignmentFilterQuery(); },
  };
  assert.equal(ctx.downloadAssignmentBatch(), "请先选择岗位");
  ctx.filters.assignments.job_description_id = "3";
  const url = ctx.downloadAssignmentBatch();
  assert.equal(url.pathname, "/api/admin/assignments/export");
  assert.equal(ctx.assignmentFilterQuery().get("handled"), "handled");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    q: "test", status: "finished", quiz_key: "demo", job_description_id: "3", start_from: "2026-11-20", end_to: "2026-11-26",
  });
  assert.equal(ctx.resetAssignmentFilters().toString(), "");
});

test("analytics export preserves date, version, score and trait filters", () => {
  const ctx = {
    ...createAdminQuizAnalyticsModule(), ...captureDownload(),
    route: { query: {
      quiz_key: "test", start_date: "2026-11-02", end_date: "2026-11-26", version_scope: "current",
      version_id: "7", score_filter_score_max: "100", score_filter_start: "70", score_filter_end: "79",
      trait_filter_combination: "A / B",
    } },
  };
  assert.equal(ctx.downloadQuizAnalyticsBatch(), "请先选择岗位");
  ctx.quizAnalyticsJobDescriptionId = "2";
  const url = ctx.downloadQuizAnalyticsBatch();
  assert.equal(url.pathname, "/api/admin/quiz-analytics/test/export");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    window: "month", version_scope: "current", version_id: "7", start_date: "2026-11-02", end_date: "2026-11-26",
    job_description_id: "2", score_filter_score_max: "100", score_filter_start: "70", score_filter_end: "79",
    trait_filter_combination: "A / B",
  });
});

test("single download is restricted to finished rows and failed requests release the button", async () => {
  const ctx = { ...createAdminApiModule(), ...captureDownload() };
  assert.equal(ctx.downloadAttemptMarkdown({ token: "test", status: "grading" }), undefined);
  assert.equal(ctx.downloadAttemptMarkdown({ token: "test", status: "finished", review_status: "pending" }).pathname,
    "/api/admin/attempts/test/export");
  const failed = { ...createAdminApiModule(), api: async () => { throw new Error("not found"); } };
  await failed.downloadAttemptAttachment("/test");
  assert.equal(failed.attemptExportBusy, false);
});
