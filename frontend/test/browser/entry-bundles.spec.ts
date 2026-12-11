import { expect, test, type Page } from "@playwright/test";

// Issue #571: only the entry URLs carry the `?v=` cache-busting query, so an
// entry bundle must never import another entry bundle by its plain name.
const cards = [
  "site-health",
  "internet-activity",
  "performance",
  "protect-status",
  "timeline",
];
const allTags = ["topology", ...cards].flatMap((name) => [
  `unifi-insights-${name}-card`,
  `unifi-insights-${name}-card-editor`,
]);

async function load(page: Page, bundle: string) {
  const requested: string[] = [];
  const errors: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (pathname.endsWith(".js")) requested.push(pathname);
  });
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("/test/browser/entry-fixture.html");
  await page.evaluate(async (url) => {
    await import(url);
  }, `/${bundle}?v=test`);
  const defined = await page.evaluate(
    (tags) => tags.filter((tag) => customElements.get(tag)),
    allTags,
  );
  expect(errors).toEqual([]);
  return { requested, defined };
}

test("topology bundle loads only hashed chunks and defines every card", async ({
  page,
}) => {
  const { requested, defined } = await load(page, "topology-card.js");
  expect(defined).toEqual(allTags);
  for (const path of requested.filter((p) => p !== "/topology-card.js")) {
    expect(path).toMatch(/^\/chunks\/[\w-]+-[\w-]{8}\.js$/);
  }
});

for (const name of cards) {
  test(`${name} bundle loads standalone`, async ({ page }) => {
    const { requested, defined } = await load(page, `${name}-card.js`);
    expect(defined).toEqual([
      `unifi-insights-${name}-card`,
      `unifi-insights-${name}-card-editor`,
    ]);
    for (const path of requested.filter((p) => p !== `/${name}-card.js`)) {
      expect(path).toMatch(/^\/chunks\/[\w-]+-[\w-]{8}\.js$/);
    }
  });
}
