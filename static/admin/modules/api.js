export function createAdminApiModule() {
  return {
    async api(url, options = {}) {
      const { quiet = false, attachment = false, ...fetchOptions } = options;
      try {
        const response = await fetch(url, {
          credentials: "same-origin",
          ...fetchOptions,
        });
        if (response.status === 401) {
          this.session = { authenticated: false, username: "" };
          this.destroyLogsChart();
          this.stopSyncPolling();
          this.stopAssignmentsPolling();
          if (!quiet) {
            this.error = "登录状态已失效";
            this.showNotice("登录状态已失效");
          }
          history.replaceState({}, "", "/admin/login");
          this.route = this.resolveRoute("/admin/login", "");
          if (typeof this.renderCurrentRoute === "function") {
            await this.renderCurrentRoute();
          }
          return null;
        }
        if (attachment && response.ok) {
          const disposition = response.headers.get("Content-Disposition") || "";
          const encoded = /(?:^|;)\s*filename\*=UTF-8''([^;]+)/i.exec(disposition)?.[1];
          const filename = encoded ? decodeURIComponent(encoded) : /filename="([\w.-]+)"/.exec(disposition)?.[1];
          if (!filename) throw new Error("下载响应无效");
          return { filename, blob: await response.blob() };
        }
        const text = await response.text();
        const data = text ? JSON.parse(text) : {};
        if (!response.ok) {
          throw new Error(data.detail || data.error || "请求失败");
        }
        return data;
      } catch (error) {
        if (!quiet) this.error = error.message || "请求失败";
        if (!quiet) this.showNotice(error.message || "请求失败");
        throw error;
      }
    },

    async downloadAttemptAttachment(url) {
      if (this.attemptExportBusy) return;
      this.attemptExportBusy = true;
      try {
        const file = await this.api(url, { attachment: true });
        if (!file) return;
        const objectUrl = URL.createObjectURL(file.blob);
        const link = document.createElement("a");
        link.href = objectUrl;
        link.download = file.filename;
        document.body.appendChild(link);
        try {
          link.click();
        } finally {
          link.remove();
          setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
        }
      } catch {
        // The API helper already reports request errors.
      } finally {
        this.attemptExportBusy = false;
      }
    },

    downloadAttemptMarkdown(item) {
      if (item?.status !== "finished" || !item.token) return;
      return this.downloadAttemptAttachment(`/api/admin/attempts/${encodeURIComponent(item.token)}/export`);
    },
  };
}
