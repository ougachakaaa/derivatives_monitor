// TEST DOUBLE API responses in a real browser against the deployed Dashboard bundle.
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const base = process.env.DM_DASHBOARD_URL || 'http://127.0.0.1:8102';
const browser = await chromium.launch({ channel: process.env.DM_BROWSER || 'msedge', headless: true });
try {
  const page = await browser.newPage();
  const requests = [];
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith('/api/skew/')) requests.push([url.pathname, url.searchParams.get('month')]);
  });

  await page.goto(base);
  for (const path of ['/healthz', '/api/health', '/api/coverage', '/api/sessions']) {
    assert.equal((await page.request.get(base + path)).status(), 200, path);
  }
  let months = ['2612', '2703'];
  let receptionUnknown = true;
  let failCoverage = false;
  let releaseReview;
  const review = new Promise(resolve => { releaseReview = resolve; });
  await page.route('**/api/coverage', route => failCoverage
    ? route.fulfill({ status: 503, json: { detail: 'TEST DOUBLE temporary coverage failure' } })
    : route.fulfill({ json: { groups: months.map(month => ({ product: 'MO', month, listed: 2, subscribed: 2,
      received: receptionUnknown ? null : 1, no_push: receptionUnknown ? null : 1 })) } }));
  await page.route('**/api/days', route => route.fulfill({ json: { days: [{ day: '20261229' }] } }));
  await page.route('**/api/skew/**', async route => {
    const url = new URL(route.request().url());
    const month = url.searchParams.get('month') || '2702';
    if (url.pathname.endsWith('/series')) return route.fulfill({ json: { points: [] } });
    const historical = url.pathname.endsWith('/minute');
    if (historical) await review;
    try {
      await route.fulfill({ json: { status: 'OK', current_usable: !historical, historical,
        scope: { product: 'MO', month, trading_day: '20261229' }, reference: { source_kind: 'SYNTHETIC' } } });
    } catch (error) {
      if (!historical) throw error;
    }
  });
  await page.reload();
  const select = page.getByLabel('MO 到期月');
  await page.waitForFunction(() => document.querySelector('#month').value === '2612');
  await select.selectOption('2703');
  await page.getByRole('button', { name: '回看指定分钟' }).click();
  await page.waitForFunction(() => document.querySelector('#history-day')?.value === '20261229');
  const requestedReview = requests.some(([path, month]) => path.endsWith('/minute') && month === '2703');
  assert.equal(requestedReview, true);
  await page.getByText('运行与数据诊断').click();
  const coverageTable = page.getByRole('region', { name: '多市场覆盖统计' });
  await coverageTable.getByText('未知', { exact: true }).first().waitFor();
  assert.equal(await coverageTable.getByText('未知', { exact: true }).count(), 4);
  assert.equal(await coverageTable.getByText(/已订阅暂无推送/).count(), 0);
  assert.equal(await select.inputValue(), '2703');
  failCoverage = true;
  await page.getByText(/覆盖统计读取失败/).waitFor();
  assert.equal(await select.inputValue(), '2703');
  months = ['2702'];
  receptionUnknown = false;
  failCoverage = false;
  await page.waitForFunction(() => document.querySelector('#month').value === '2702');
  assert.equal(await select.locator('option[value="2612"]').count(), 0);
  await coverageTable.getByText('已订阅暂无推送 (1)', { exact: true }).waitFor();
  releaseReview();
  await page.waitForResponse(response => response.url().includes('/api/skew/series') &&
    new URL(response.url()).searchParams.get('month') === '2702', { timeout: 12000 });
  const changed = requests.length;
  await page.waitForResponse(response => response.url().includes('/api/skew/latest') &&
    new URL(response.url()).searchParams.get('month') === '2702', { timeout: 12000 });
  assert(requests.slice(changed).every(([, month]) => month === '2702'));
  assert.equal(await page.getByText('历史分钟', { exact: true }).count(), 0);
  months = [];
  await page.waitForFunction(() => document.querySelector('#month').value === '');
  await page.waitForResponse(response => response.url().includes('/api/skew/latest') &&
    !new URL(response.url()).searchParams.has('month'), { timeout: 12000 });
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({ browser: browser.version(), TEST_DOUBLE: true, initial: '2612', unknownCells: 4,
    preserved: '2703', rollover: '2702', empty: 'service default', pageErrors: errors.length,
    latest: requests.filter(([path]) => path.endsWith('/latest')),
    series: requests.filter(([path]) => path.endsWith('/series')) }));
} finally {
  await browser.close();
}
