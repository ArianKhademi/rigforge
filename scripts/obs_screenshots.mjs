#!/usr/bin/env node
// Screenshots of Grafana views for the observability docs, taken with the
// Playwright Chromium the web tests already install.
//
//   node scripts/obs_screenshots.mjs <name> <grafana path or explore:trace:<id>> [more pairs...]
//
// HEIGHT sets the viewport height (default 1000); Grafana's Explore view
// scrolls inside the page, so a long trace needs a tall viewport rather
// than FULL_PAGE=1.
//
// Anonymous visitors are Viewers, which is enough for dashboards; Explore
// (the explore:trace: form) needs a login: set GRAFANA_ADMIN_PASSWORD (and
// GRAFANA_ADMIN_USER if it is not "admin") and the page signs in with basic auth.
//
// Writes docs/observability/img/<name>.png. Needs `make obs-up`.
import { createRequire } from "node:module";
import { mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(resolve(root, "web/package.json"));
const { chromium } = require("@playwright/test");

const GRAFANA = process.env.GRAFANA_URL ?? "http://localhost:3000";
const outDir = resolve(root, "docs/observability/img");
mkdirSync(outDir, { recursive: true });

function target(spec) {
  if (spec.startsWith("explore:trace:")) {
    const id = spec.slice("explore:trace:".length);
    const panes = {
      a: {
        datasource: "tempo",
        queries: [{ refId: "A", datasource: { type: "tempo", uid: "tempo" }, queryType: "traceql", query: id }],
        range: { from: "now-6h", to: "now" },
      },
    };
    return `${GRAFANA}/explore?schemaVersion=1&orgId=1&kiosk&panes=${encodeURIComponent(JSON.stringify(panes))}`;
  }
  return GRAFANA + spec;
}

const args = process.argv.slice(2);
if (args.length < 2 || args.length % 2) {
  console.error("usage: obs_screenshots.mjs <name> <path> [<name> <path> ...]");
  process.exit(2);
}
const browser = await chromium.launch();
const height = Number(process.env.HEIGHT ?? 1000);
const login = process.env.GRAFANA_ADMIN_PASSWORD
  ? { httpCredentials: { username: process.env.GRAFANA_ADMIN_USER ?? "admin", password: process.env.GRAFANA_ADMIN_PASSWORD } }
  : {};
const page = await browser.newPage({ viewport: { width: 1600, height }, colorScheme: "dark", ...login });
for (let i = 0; i < args.length; i += 2) {
  const [name, spec] = [args[i], args[i + 1]];
  await page.goto(target(spec), { waitUntil: "networkidle" });
  await page.waitForTimeout(Number(process.env.SETTLE_MS ?? 3000));
  const file = resolve(outDir, `${name}.png`);
  await page.screenshot({ path: file, fullPage: process.env.FULL_PAGE === "1" });
  console.log(`wrote ${file}`);
}
await browser.close();
