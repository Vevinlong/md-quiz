import { SESSION_HEADER } from "./constants.js";

export function createPublicApiModule() {
  return {
          async api(url, options = {}) {
            const { manageState = true, ...requestOptions } = options;
            const headers = new Headers(requestOptions.headers || {});
            if (this.sessionId) headers.set(SESSION_HEADER, this.sessionId);
            const response = await fetch(url, {
              credentials: "same-origin",
              ...requestOptions,
              headers,
            });
            const text = await response.text();
            const data = text ? JSON.parse(text) : {};
            if (!response.ok) {
              const detail = data.detail;
              const message = (typeof detail === "object" ? detail?.message : detail) || data.error || "请求失败";
              if (detail?.code === "public_attempt_already_taken") {
                this.state = {
                  token: this.route.token,
                  step: "unavailable",
                  assignment: {},
                  unavailable: { code: detail.code, title: "无法重复作答", message },
                };
                await this.syncFromState();
              }
              if (manageState) {
                this.error = message;
              }
              const error = new Error(message);
              error.code = detail?.code || "";
              throw error;
            }
            if (manageState) {
              this.error = "";
            }
            return data;
          },
  };
}
