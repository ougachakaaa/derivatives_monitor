// Read-only browser checks for an already running stack (isolated or formal).
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const [dashboard, query] = process.argv.slice(2);
const browser = await chromium.launch({ headless: true });
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const response = await page.goto(dashboard);
  assert.equal(response.status(), 200);
  const diagnostics = page.getByText('运行与数据诊断', { exact: true });
  await diagnostics.click();
  await page.getByTestId('rows').waitFor();
  for (const url of [new URL('/healthz', dashboard), new URL('/api/health', dashboard),
                     new URL('/healthz', query), new URL('/docs', query)]) {
    const result = await page.request.get(url.href, { timeout: 10000 });
    assert.equal(result.status(), 200, url.href);
  }
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ browser: browser.version(), dashboard, query, diagnostics: 'rendered' }));
} finally {
  await browser.close();
}
