// Opens the review desk on a desktop and a phone, fixes the misread receipt the way a person
// would, checks the page with axe, and takes the README screenshots.
// Usage: node shots.mjs <page-url> <out-dir>
import AxeBuilder from "@axe-core/playwright";
import { chromium } from "playwright";

const [url, out] = process.argv.slice(2);
const browser = await chromium.launch();
const errors = [];
for (const [name, viewport] of [["desktop", { width: 1440, height: 900 }], ["phone", { width: 390, height: 844 }]]) {
  const page = await (await browser.newContext({ viewport })).newPage();
  const shot = async (n) => { if (name === "desktop") await page.screenshot({ path: `${out}/${n}.png` }); };
  page.on("pageerror", (e) => errors.push(`${name}: ${e.message}`));
  await page.goto(url);
  await page.locator("body[data-ready]").waitFor();
  await page.evaluate(() => document.fonts.ready);
  if ((await page.evaluate(() => document.body.dataset.checks)) !== "ok") errors.push(`proofs failed: ${await page.locator("#checked").textContent()}`);
  await page.screenshot({ path: `${out}/${name}.png` });
  const before = await page.locator("#report .sum").first().innerText();
  // The misread total: click the printed one, approve, and it counts.
  await page.locator('.paper [data-f="total"]').click();
  if (!/adds up now/.test(await page.locator("#why").innerText())) errors.push(`${name}: the printed total didn't settle the checks`);
  await shot("fixed");
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  await page.locator(".stamp").waitFor();
  await page.waitForTimeout(300);
  await shot("approved");
  if ((await page.locator("#report .sum").first().innerText()) === before) errors.push(`${name}: the approved receipt isn't in the report`);
  await page.locator("[data-next]").click();
  await shot("next");
  if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)) errors.push(`${name}: the page scrolls sideways`);
  const { violations } = await new AxeBuilder({ page }).analyze();
  errors.push(...violations.map((v) => `${name}: ${v.id} on ${v.nodes[0].target}`));
}
await browser.close();
if (errors.length) {
  console.error(errors.join("\n"));
  process.exit(1);
}
