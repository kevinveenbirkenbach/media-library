const { test, expect } = require("@playwright/test");
const {
  normalizeBaseUrl,
  parseStrictBoolean,
  probeForgedIdentity,
  requireDotenvValue,
} = require("./personas");

const ADMIN_GROUP = "/roles/web-app-cst-media-library/administrator";
const APP_PATHS = ["/", "/api/me", "/api/facets", "/api/search?q=probe"];

test.use({ ignoreHTTPSErrors: true });

test("forged-identity: forged identity headers reach no Media Library route", async ({ request }) => {
  const baseUrl = normalizeBaseUrl(requireDotenvValue(process.env.APP_BASE_URL, "APP_BASE_URL"));
  const adminUsername = requireDotenvValue(process.env.ADMIN_USERNAME, "ADMIN_USERNAME");
  const adminEmail = requireDotenvValue(process.env.ADMIN_EMAIL, "ADMIN_EMAIL");
  const prometheusIntegration = parseStrictBoolean(
    process.env.PROMETHEUS_INTEGRATION_ACTIVE,
    "PROMETHEUS_INTEGRATION_ACTIVE",
  );

  const results = await probeForgedIdentity(request, {
    baseUrl,
    paths: APP_PATHS,
    identity: { username: adminUsername, email: adminEmail, groups: ADMIN_GROUP },
    prometheusIntegration,
  });

  for (const result of results.filter((entry) => APP_PATHS.includes(entry.path))) {
    expect(
      result.status >= 200 && result.status < 300,
      `${result.path}: a forged X-Forwarded-Groups MUST NOT reach the app (got ${result.status})`,
    ).toBe(false);
  }
});
