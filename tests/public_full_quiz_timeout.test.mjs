import assert from "node:assert/strict";
import { test } from "node:test";
import { createPublicFullQuizModule } from "../static/public/modules/pages/full-quiz.js";

function setup(t, remaining = 1) {
  let now = 0;
  let tick;
  let requestTimeout;
  t.mock.method(globalThis.performance, "now", () => now);
  globalThis.localStorage = { getItem: () => null };
  globalThis.window = {
    setInterval: (callback) => { tick = callback; return 1; },
    clearInterval: () => { tick = undefined; },
    setTimeout: (callback) => { requestTimeout = callback; return 2; },
    clearTimeout: () => { requestTimeout = undefined; },
  };
  const vm = {
    ...createPublicFullQuizModule(),
    state: { quiz: { remaining_seconds: remaining, time_limit_seconds: 60 } },
    route: { token: "test-attempt" },
    viewCard: "full-quiz",
    timingIgnored: () => false,
    async syncFromState() {
      this.stopTotalTimer();
      this.viewCard = this.state.step;
    },
  };
  return {
    vm,
    advance: (time) => { now = time; return tick?.(); },
    expireRequest: () => requestTimeout(),
  };
}

test("timeout closes manual confirmation and only exits after server confirmation", async (t) => {
  const { vm, advance } = setup(t);
  let requests = 0;
  vm.api = async (path, options) => {
    assert.equal(path, "/api/public/attempt/test-attempt");
    assert.equal(options.method, undefined);
    return { step: ++requests === 2 ? "done" : "quiz" };
  };
  vm.showConfirmSubmit();
  vm.startTotalTimer();
  assert.equal(requests, 0);
  await advance(2000);
  assert.equal(vm.totalRemainingSeconds, 0);
  assert.equal(vm.confirmSubmitVisible, false);
  assert.equal(vm.viewCard, "full-quiz");
  assert.ok(vm.totalTimeoutStatus);
  await vm.confirmSubmit();
  await vm.saveAnswer({ qid: "Q1" }, "late");
  await advance(4999);
  assert.equal(requests, 1);
  await advance(5000);
  assert.equal(requests, 2);
  assert.equal(vm.viewCard, "done");
  assert.equal(vm.totalTimer, null);
});

test("a stalled status request is aborted and retried without overlapping requests", async (t) => {
  const { vm, advance, expireRequest } = setup(t);
  let requests = 0;
  vm.api = (_path, { signal }) => {
    if (++requests === 2) return Promise.resolve({ step: "done" });
    return new Promise((_, reject) => signal.addEventListener("abort", reject, { once: true }));
  };
  vm.startTotalTimer();
  const pending = advance(1000);
  await advance(5000);
  assert.equal(requests, 1);
  expireRequest();
  await pending;
  assert.match(vm.totalTimeoutStatus, /重试/);
  await advance(8000);
  assert.equal(vm.viewCard, "done");
});

test("untimed sessions do not poll and a stale response cannot change a new route", async (t) => {
  const { vm, advance } = setup(t, 0);
  let resolve;
  vm.api = () => new Promise((done) => { resolve = done; });
  vm.timingIgnored = () => true;
  vm.startTotalTimer();
  assert.equal(vm.totalTimer, null);
  assert.equal(resolve, undefined);
  vm.timingIgnored = () => false;
  vm.startTotalTimer();
  assert.equal(typeof resolve, "function");
  vm.route.token = "another-attempt";
  resolve({ step: "done" });
  await advance(1000);
  assert.equal(vm.viewCard, "full-quiz");
});
