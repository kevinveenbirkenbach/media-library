const { test, expect } = require("@playwright/test");
const { resolveTimeout } = require("./timeouts");
const { apiFetchOnion, runAdminFlow } = require("./personas");

const UNKNOWN_SOURCE = "playwright-unknown-source";

test.use({ ignoreHTTPSErrors: true });

test("administrator: app -> /api/me administrator -> editor gate admits -> universal logout", async ({ page }) => {
  await runAdminFlow(page, {
    adminInteraction: async (interactivePage) => {
      const origin = new URL(interactivePage.url()).origin;

      const me = await apiFetchOnion(interactivePage.request, `${origin}/api/me`, {
        method: "GET",
        maxRedirects: 0,
        failOnStatusCode: false,
        timeout: resolveTimeout(30_000),
      });
      expect(me.status(), "the administrator MUST reach /api/me through oauth2-proxy").toBe(200);
      const body = await me.json();
      expect(body.role, "the administrator group MUST map to the app role administrator").toBe("administrator");
      expect(body.oauth2, "the role MUST run the app with ML_OAUTH2=true").toBe(true);

      const edit = await apiFetchOnion(
        interactivePage.request,
        `${origin}/api/collection/${UNKNOWN_SOURCE}?collection_path=probe`,
        {
          method: "PUT",
          data: {},
          maxRedirects: 0,
          failOnStatusCode: false,
          timeout: resolveTimeout(30_000),
        },
      );
      expect(
        edit.status(),
        "the editor gate MUST admit the administrator, so an unknown source answers 404 instead of 403",
      ).toBe(404);
    },
  });
});
