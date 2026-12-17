// CodexBar local provider plugin for Tencent Cloud TokenHub Personal Token Plan.
// Install by copying to ~/.config/codexbar/providers/tencent-tokenhub.js
// Requires the AI Usage Dashboard server running locally (default: http://127.0.0.1:2828).

defineProvider({
  id: "tencent-tokenhub",
  name: "Tencent TokenHub",
  icon: { monogram: "TH", tint: "#06b6d4" },
  endpoints: [{ setting: "BASE_URL", policy: "https-or-loopback-http" }],
  dashboardURL: { setting: "BASE_URL" },
  settings: [
    {
      key: "BASE_URL",
      title: "AI Usage Dashboard URL",
      subtitle: "Local AI Usage Dashboard endpoint (default: http://127.0.0.1:2828).",
      type: "plain",
    },
  ],
  async fetchUsage(ctx) {
    const rawBase = String(ctx.settings.BASE_URL || "http://127.0.0.1:2828").trim();
    const baseUrl = rawBase.replace(/\/+$/, "");
    const response = await ctx.http.getJSON(`${baseUrl}/api/codexbar/tencent`);
    return response.json;
  },
});
