const { test, expect } = require("@playwright/test");
const { resolveTimeout } = require("./timeouts");
const { skipUnlessServiceDisabled } = require("./service-gating");
const { apiFetchOnion, normalizeBaseUrl, requireDotenvValue } = require("./personas");

const ROUTES = [
  { method: "GET", path: "/" },
  { method: "GET", path: "/api/me" },
  { method: "GET", path: "/api/facets" },
  { method: "GET", path: "/api/search?q=probe" },
  { method: "GET", path: "/api/file/probe?collection_path=probe&item=probe" },
  { method: "PUT", path: "/api/collection/probe?collection_path=probe", data: { tags: ["probe"] } },
  { method: "POST", path: "/api/reindex" },
];

test.use({ ignoreHTTPSErrors: true });

test("fail-closed: without SSO every Media Library route answers 403", async ({ request }) => {
  skipUnlessServiceDisabled("sso");
  const baseUrl = normalizeBaseUrl(requireDotenvValue(process.env.APP_BASE_URL, "APP_BASE_URL"));

  for (const route of ROUTES) {
    const response = await apiFetchOnion(request, `${baseUrl}${route.path}`, {
      method: route.method,
      data: route.data,
      maxRedirects: 0,
      failOnStatusCode: false,
      timeout: resolveTimeout(30_000),
    });
    expect(
      response.status(),
      `${route.method} ${route.path} MUST answer 403 while ML_OAUTH2=true and no oauth2-proxy forwards a group`,
    ).toBe(403);
  }
});
