// Capture desktop and iPhone screenshots of the preview console (synthetic data).
// Usage: node ops/screenshots.cjs <base-url> <assertion-file> <output-dir> [scale]
const { chromium, devices } = require('playwright');
const { readFileSync, mkdirSync } = require('node:fs');

(async () => {

const [base, assertionFile, out, scale = '2'] = process.argv.slice(2);
const assertion = readFileSync(assertionFile, 'utf8').trim();
mkdirSync(out, { recursive: true });
const browser = await chromium.launch();
const headers = { 'Cf-Access-Jwt-Assertion': assertion };
const desktop = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: Number(scale), extraHTTPHeaders: headers });
const phone = await browser.newContext({ ...devices['iPhone 15'], extraHTTPHeaders: headers });
const page = await desktop.newPage();
await page.goto(base + '/customers');
const customers = await page.$$eval('.customer-card .card-head > a', (links) => links.filter((link) => link.textContent.includes('Northwind')).map((link) => link.getAttribute('href')));
await page.goto(base + '/');
const plan = await page.$eval('a[href^="/promotions/"]', (link) => link.getAttribute('href')).catch(() => null);
const targets = [['overview', '/'], ['customers', '/customers'], ['customer', customers[0]], ['promotion', plan],
  ['new-demo', '/customers/new-demo'], ['new-demo-form', '/customers/new-demo?template=vlyntro-crm'], ['servers', '/servers'], ['server', '/servers/vlyntro-core-01'], ['server-settings', '/servers/vlyntro-core-01/settings'], ['search', '/search?q=crm'],
  ['onboarding', '/servers/harbor-vps'], ['resources', '/resources'], ['audit', '/audit'], ['backups', '/backups'],
  ['backup', '/backups/vlyntro-core-01/crm-pine-pixel'], ['backup-failing', '/backups/vlyntro-dev/vlyntro-crm'], ['applications', '/applications'],
  ['github', '/applications/github'], ['github-approved', '/applications/github/1472467021'],
  ['github-changed', '/applications/github/880101'], ['github-new', '/applications/github/880102'],
  ['github-approve', '/applications/approve/9e1d4c7a2b6f0835'], ['github-new-agent', '/applications/github/880106'],
  ['github-ai', '/applications/github/880103'], ['github-workflow', '/applications/github/880106/workflow'],
  ['settings', '/settings']].filter(([, path]) => path);
for (const [name, path] of targets) {
  await page.goto(base + path);
  await page.screenshot({ path: `${out}/desktop-${name}.png`, fullPage: true });
  const mobile = await phone.newPage();
  await mobile.goto(base + path);
  // Grow the viewport to the page instead of fullPage: mobile full-page capture draws fixed bars mid-page.
  const height = await mobile.evaluate(() => document.documentElement.scrollHeight);
  await mobile.setViewportSize({ width: devices['iPhone 15'].viewport.width, height });
  await mobile.screenshot({ path: `${out}/mobile-${name}.png` });
  await mobile.close();
}
console.log(targets.map(([name]) => name).join(' '));
await browser.close();
})();
