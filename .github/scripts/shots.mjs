// Opens the demo page, checks its proofs pass, reviews the misread receipt the
// way a person would, and takes the README screenshots.
// Usage: node shots.mjs <page-url> <out-dir>
import { chromium } from "playwright";

const [url, out] = process.argv.slice(2);
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1400, height: 900 }, colorScheme: "dark", deviceScaleFactor: 2 });
const errors = [];
page.on("pageerror", (e) => errors.push(`page error: ${e.message}`));
await page.goto(url, { waitUntil: "networkidle" });
await page.waitForFunction(() => document.body.dataset.ready === "1", null, { timeout: 20_000 });
if ((await page.evaluate(() => document.body.dataset.checks)) !== "ok") errors.push(`proofs failed: ${await page.locator("#checked").textContent()}`);

// The misread office-supplies receipt.
await page.locator("#receipts button", { hasText: "Papeterie Nord" }).click();
await page.locator("#review").scrollIntoViewIfNeeded();
await page.evaluate(() => window.scrollBy(0, -90));
await page.waitForTimeout(300);
await page.screenshot({ path: `${out}/review.png` });

await page.fill('#fix input[name="total"]', "45.00");
await page.waitForTimeout(150);
const checks = await page.locator("#checks").textContent();
if (!/All checks pass/.test(checks ?? "")) errors.push(`expected the fix to pass the checks, got: ${checks}`);
await page.locator('#fix button[type="submit"]').click();
await page.locator("#tab2").click();
const saved = await page.locator("#saved").textContent();
if (!/412/.test(saved ?? "")) errors.push(`expected a 412 from the second tab, got: ${saved}`);
await page.locator(".trace summary").click();
await page.evaluate(() => window.scrollBy(0, 60));
await page.waitForTimeout(200);
await page.screenshot({ path: `${out}/fixed.png` });

await page.locator("#report").scrollIntoViewIfNeeded();
await page.evaluate(() => window.scrollBy(0, -20));
await page.waitForTimeout(200);
await page.screenshot({ path: `${out}/report.png` });

await browser.close();
if (errors.length) {
  console.error(errors.join("\n"));
  process.exit(1);
}
