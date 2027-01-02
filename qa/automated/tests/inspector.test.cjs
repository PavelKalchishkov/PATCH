const { test, before, after, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const base = (process.env.BASE_URL || 'https://patch-staging.up.railway.app').replace(/\/$/, '');
let browser, context, page, state, reportId, taskRoute;
const failuresDirectory = path.resolve(__dirname, '../test-results/inspector');
const heading = name => page.getByRole('heading', { name, exact: true });
async function visible(locator) {
  await locator.waitFor({ state: 'visible' });
  assert.equal(await locator.isVisible(), true);
}
async function open(route) {
  const response = await page.goto(base + route, { waitUntil: 'domcontentloaded', timeout: 25000 });
  assert.equal(response.status(), 200, `GET ${route}`);
  assert.equal(new URL(page.url()).pathname, new URL(base + route).pathname, `Unexpected redirect: ${route}`);
  return response;
}
async function postInvalid(route, fields, expected) {
  await open(route);
  const token = await page.locator('main [name=csrfmiddlewaretoken]').first().inputValue();
  const response = await page.request.post(base + route, {
    form: { csrfmiddlewaretoken: token, ...fields },
    headers: { Referer: base + route, 'Accept-Language': 'en-US,en;q=0.9' },
    maxRedirects: 0,
  });
  assert.equal(response.status(), 400, `Invalid POST ${route} must not succeed`);
  const html = await response.text();
  const { errors, language } = await page.evaluate(content => {
    const document = new DOMParser().parseFromString(content, 'text/html');
    return { errors: [...document.querySelectorAll('.errorlist')].map(element => element.textContent), language: document.documentElement.lang };
  }, html);
  for (const message of expected) assert.ok(errors.some(error => error.includes(message)),
    `Missing validation: ${message}; language=${language}; errors=${JSON.stringify(errors)}`);
}

before(async () => {
  assert.ok(process.env.PATCH_INSPECTOR_EMAIL && process.env.PATCH_INSPECTOR_PASSWORD,
    'Set PATCH_INSPECTOR_EMAIL and PATCH_INSPECTOR_PASSWORD; credentials are never stored in files.');
  browser = await chromium.launch({
    headless: process.env.HEADED !== '1',
    ...(process.env.BROWSER_EXECUTABLE ? { executablePath: process.env.BROWSER_EXECUTABLE } : {}),
  });
  const loginContext = await browser.newContext({ locale: 'en-US' });
  try {
    const loginPage = await loginContext.newPage();
    await loginPage.goto(base + '/accounts/login/', { timeout: 25000 });
    try {
      await loginPage.locator('[name=username]').fill(process.env.PATCH_INSPECTOR_EMAIL);
      await loginPage.locator('[name=password]').fill(process.env.PATCH_INSPECTOR_PASSWORD);
      await Promise.all([
        loginPage.waitForURL(url => url.pathname !== '/accounts/login/', { timeout: 15000 }),
        loginPage.getByRole('button', { name: 'Continue', exact: true }).click(),
      ]);
    } catch {
      throw new Error('Inspector login failed; check the account and staging availability.');
    }
    assert.match(await loginPage.locator('.account-text').innerText(), /Inspector/,
      'The supplied account must have an approved Inspector role.');
    await loginPage.goto(base + '/reports/moderation/');
    const firstReport = loginPage.locator('a.review-card').first();
    if (await firstReport.count()) reportId = new URL(await firstReport.getAttribute('href'), base).searchParams.get('report');
    await loginPage.goto(base + '/repairs/assignments/');
    const firstTask = loginPage.locator('.task-card h2 a').first();
    if (await firstTask.count()) taskRoute = await firstTask.getAttribute('href');
    // Retained in memory only. Logout runs last because these contexts share the server session.
    state = await loginContext.storageState();
  } finally { await loginContext.close(); }
});
after(async () => {
  // Also close the server session when running just one test with --test-name-pattern.
  try {
    if (browser && state) {
      const cleanup = await browser.newContext({ storageState: state });
      try {
        const response = await cleanup.request.get(base + '/accounts/profile/', { maxRedirects: 0 });
        if (response.status() === 200) {
          const token = (await response.text()).match(/name="csrfmiddlewaretoken"\s+value="([^"]+)"/)?.[1];
          assert.ok(token, 'Missing logout CSRF token during cleanup');
          const logout = await cleanup.request.post(base + '/accounts/logout/', {
            form: { csrfmiddlewaretoken: token }, headers: { Referer: base + '/accounts/profile/' }, maxRedirects: 0,
          });
          assert.equal(logout.status(), 302, 'Failed to close the test session');
        } else assert.equal(response.status(), 302, 'Could not verify session cleanup');
      } finally { await cleanup.close(); }
    }
  } finally { await browser?.close(); }
});
beforeEach(async () => {
  context = await browser.newContext({ storageState: state, locale: 'en-US', viewport: { width: 1440, height: 900 } });
  page = await context.newPage();
  page.setDefaultTimeout(10000);
});
afterEach(async t => {
  if (t.error && page && !page.isClosed()) {
    await fs.mkdir(failuresDirectory, { recursive: true });
    await page.screenshot({ path: path.join(failuresDirectory, t.name.replace(/[^a-zA-Z0-9-]/g, '_') + '.png'), fullPage: true }).catch(() => {});
  }
  await context?.close();
});

// Проверява ролята на инспектора и видимостта на връзките за преглед и възлагане на ремонти в основното меню.
test('INS-01 authenticated inspector navigation and role', async () => {
  await open('/reports/moderation/');
  assert.match(await page.locator('.account-text').innerText(), /Inspector/);
  for (const route of ['/reports/moderation/', '/repairs/assignments/', '/repairs/assignments/new/'])
    await visible(page.locator(`nav.nav a[href="${route}"]`));
  for (const route of ['/accounts/users/', '/repairs/available/', '/reports/submit/'])
    assert.equal(await page.locator(`nav.nav a[href="${route}"]`).count(), 0);
});

const pages = [
  ['INS-02', '/reports/moderation/', 'Review'],
  ['INS-03', '/repairs/assignments/', 'Repair tasks'],
  ['INS-04', '/repairs/assignments/new/', 'Assign repair'],
  ['INS-05', '/repairs/contracts/', 'Contracts'],
  ['INS-06', '/repairs/contracts/new/', 'New contract'],
  ['INS-07', '/repairs/contractors/new/', 'New contractor'],
  ['INS-08', '/repairs/notifications/', 'Notifications'],
  ['INS-09', '/damages/catalog/', 'Damage catalog'],
];
// Проверява за всяка разрешена страница успешното зареждане, очакваното заглавие и английския език на документа.
for (const [id, route, title] of pages) test(`${id} permitted page: ${route}`, async () => {
  await open(route);
  // Contracts uses an intentionally screen-reader-only heading.
  assert.equal(await heading(title).count(), 1);
  assert.equal(await page.locator('html').getAttribute('lang'), 'en');
});

// Проверява дали сървърът отказва с HTTP 403 директния достъп на инспектора до профили, редактора на зони и налична работа.
for (const [id, route] of [
  ['INS-10', '/accounts/users/'], ['INS-11', '/damages/zone-editor/'], ['INS-12', '/repairs/available/'],
]) test(`${id} forbidden direct URL: ${route}`, async () => {
  const response = await page.goto(base + route);
  assert.equal(response.status(), 403, 'Inspector must be rejected by the server, not just hidden navigation');
  assert.equal(new URL(page.url()).pathname, route);
});

// Проверява дали отварянето на гражданската форма за сигнал пренасочва инспектора към страницата за модерация.
test('INS-13 report submission redirects inspector to moderation', async () => {
  const response = await page.goto(base + '/reports/submit/');
  assert.equal(response.status(), 200);
  assert.equal(new URL(page.url()).pathname, '/reports/moderation/');
  await visible(heading('Review'));
});
// Проверява имейла и ролята в профила на инспектора и липсата на полета за промяна на собствените права.
test('INS-14 profile is inspector and exposes no role editor', async () => {
  await open('/accounts/profile/');
  assert.match(await page.locator('.profile-id').innerText(), /Inspector/);
  assert.equal(await page.locator('main [name=role], main [name=is_superuser], main [name=is_staff]').count(), 0);
  assert.equal(await page.locator('[name=email]').inputValue(), process.env.PATCH_INSPECTOR_EMAIL);
});
// Проверява дали разделите за ремонти запазват избора в адреса и отбелязват текущия раздел като активен.
test('INS-15 repair tabs and active selection', async () => {
  await open('/repairs/assignments/');
  const tabs = await page.locator('.inbox-tabs a').evaluateAll(elements => elements.map(el => el.getAttribute('href')));
  assert.ok(tabs.length >= 6);
  for (const href of tabs) {
    await page.locator(`.inbox-tabs a[href="${href}"]`).click();
    await visible(heading('Repair tasks'));
    assert.equal(new URL(page.url()).search, href);
    assert.equal(await page.locator(`.inbox-tabs a[href="${href}"]`).getAttribute('aria-current'), 'page');
  }
});
// Проверява дали непознат раздел за ремонти активира раздела с всички задачи.
test('INS-16 invalid repair tab falls back to All', async () => {
  await open('/repairs/assignments/?tab=qa-nonexistent');
  assert.equal(await page.locator('.inbox-tabs a[aria-current=page]').getAttribute('href'), '?tab=all');
});
// Проверява дали връзката от модерацията към чакащите проверка ремонти отваря списъка със задачи в раздел check.
test('INS-17 moderation links to repairs awaiting inspection', async () => {
  await open('/reports/moderation/');
  await page.getByRole('link', { name: 'Repairs awaiting inspection', exact: true }).click();
  assert.equal(new URL(page.url()).pathname, '/repairs/assignments/');
  assert.equal(new URL(page.url()).searchParams.get('tab'), 'check');
  await visible(heading('Repair tasks'));
});
// Проверява навигацията между договори и изпълнители и съответните връзки за нов запис.
test('INS-18 contracts and contractors tabs navigate', async () => {
  await open('/repairs/contracts/');
  await page.locator('main a[href="?tab=contractors"]').click();
  await visible(page.getByRole('link', { name: 'New contractor', exact: true }));
  await page.locator('main nav a[href="?"]').click();
  await visible(page.getByRole('link', { name: 'New contract', exact: true }));
});
// Проверява дали каталогът е само за четене за инспектора и разделите за каталог и референтни цени се превключват правилно.
test('INS-19 catalog is read-only and price tab works', async () => {
  await open('/damages/catalog/');
  assert.equal(await page.locator('#price-save, #price-form, input[name^="custom-"]').count(), 0);
  await page.getByRole('tab', { name: /^Reference price list/ }).click();
  assert.equal(await page.locator('#tab-prices').getAttribute('aria-selected'), 'true');
  await visible(page.locator('#panel-prices'));
  await page.locator('#tab-catalog').click();
  assert.equal(await page.locator('#tab-catalog').getAttribute('aria-selected'), 'true');
  await visible(page.locator('#panel-catalog'));
});
// Проверява дали филтърът за непрочетени известия задава show=unread и запазва страницата достъпна.
test('INS-20 notifications unread filter', async () => {
  await open('/repairs/notifications/');
  await page.getByRole('link', { name: /^Unread\s*\d+/ }).click();
  assert.equal(new URL(page.url()).searchParams.get('show'), 'unread');
  await visible(heading('Notifications'));
});
// Проверява дали възлагане без задължителните данни се отхвърля със съобщение за липсващи полета.
test('INS-21 server rejects assignment without required fields', async () => {
  await postInvalid('/repairs/assignments/new/', {}, ['This field is required.']);
});
// Проверява дали срок за възлагане в миналото се отхвърля със съобщение за бъдеща дата.
test('INS-22 server rejects past assignment deadline', async () => {
  await postInvalid('/repairs/assignments/new/', { deadline: '2000-01-01T10:00' }, ['Choose a future deadline.']);
});
// Проверява дали празният договор показва грешки за задължителните полета и липсващата категория.
test('INS-23 server rejects contract without required fields', async () => {
  await postInvalid('/repairs/contracts/new/', {}, ['This field is required.', 'Select at least one category.']);
});
// Проверява дали крайна дата на договор преди началната се отхвърля със съответното съобщение.
test('INS-24 server rejects reversed contract dates', async () => {
  await postInvalid('/repairs/contracts/new/', { valid_from: '2030-02-02', valid_until: '2030-02-01' }, ['Valid until must be on or after valid from.']);
});
// Проверява дали формата за нов изпълнител отхвърля липсващото име на фирма.
test('INS-25 server rejects contractor without company name', async () => {
  await postInvalid('/repairs/contractors/new/', {}, ['This field is required.']);
});
// Проверява дали POST за нов изпълнител без CSRF токен връща HTTP 403.
test('INS-26 CSRF protection rejects tokenless invalid POST', async () => {
  const response = await page.request.post(base + '/repairs/contractors/new/', {
    form: {}, headers: { Referer: base + '/repairs/contractors/new/' }, maxRedirects: 0,
  });
  assert.equal(response.status(), 403);
});
// Проверява превключването към български, запазването му при отваряне на възлагането и връщането към английски.
test('INS-27 BG and EN inspector localization persists', async () => {
  await open('/reports/moderation/');
  await page.getByRole('button', { name: 'BG', exact: true }).click();
  await visible(heading('Преглед'));
  await page.locator('nav.nav a[href="/repairs/assignments/new/"]').click();
  await visible(heading('Възложи ремонт'));
  assert.equal(await page.locator('html').getAttribute('lang'), 'bg');
  await page.getByRole('button', { name: 'EN', exact: true }).click();
  await visible(heading('Assign repair'));
});
// Проверява мобилното меню, навигацията към модерацията и липсата на хоризонтално преливане при 390 × 844 пиксела.
for (const [id, route] of [
  ['INS-28', '/reports/moderation/'], ['INS-29', '/repairs/assignments/new/'],
  ['INS-30', '/repairs/contracts/new/'], ['INS-31', '/damages/catalog/'],
]) test(`${id} mobile layout: ${route}`, async () => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(route);
  await page.getByRole('button', { name: 'Menu', exact: true }).click();
  const menuLink = page.locator('nav.nav a[href="/reports/moderation/"]');
  await visible(menuLink);
  await menuLink.click();
  await visible(heading('Review'));
  await open(route);
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: innerWidth }));
  assert.ok(widths.document <= widths.viewport, `Horizontal overflow: ${JSON.stringify(widths)}`);
});
// Проверява дали разрешените страници на инспектора се зареждат без необработени JavaScript грешки и HTTP отговори 5xx от приложението.
test('INS-32 inspector pages have no uncaught JS errors or HTTP 5xx', async () => {
  const errors = [], serverErrors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => {
    if (response.status() >= 500 && new URL(response.url()).origin === new URL(base).origin)
      serverErrors.push(`${response.status()} ${new URL(response.url()).pathname}`);
  });
  for (const [, route] of pages) { await open(route); await page.waitForLoadState('load'); }
  assert.deepEqual(errors, []);
  assert.deepEqual(serverErrors, []);
});
// При наличен сигнал за модерация проверява достъпа на инспектора до подробностите и оригиналната снимка.
test('INS-33 existing moderation report detail and photo', async t => {
  if (!reportId) { t.skip('No pending report exists; requires an isolated Citizen-created test report.'); return; }
  await open(`/reports/registry/${reportId}/`);
  await visible(page.locator('main h2').first());
  const response = await page.request.get(base + `/reports/registry/${reportId}/original/`);
  assert.equal(response.status(), 200);
  assert.match(response.headers()['content-type'], /^image\//);
});
// При наличен сигнал с връзка за оценка проверява дали формата за оценяване се отваря, без да се записват данни.
test('INS-34 existing report estimate form opens without saving', async t => {
  if (!reportId) { t.skip('No pending report exists; no cost estimate can be inspected.'); return; }
  await open(`/reports/registry/${reportId}/`);
  const estimate = page.locator('main a[href$="/estimate/"]').first();
  if (!(await estimate.count())) { t.skip('Selected report has no create-estimate link in its current state.'); return; }
  await estimate.click();
  assert.equal(new URL(page.url()).pathname, `/reports/registry/${reportId}/estimate/`);
  await visible(page.locator('main form').first());
});
// При налична ремонтна задача проверява дали инспекторът може да отвори подробностите ѝ.
test('INS-35 existing repair detail opens', async t => {
  if (!taskRoute) { t.skip('No repair tasks exist; requires a test contract and assigned test report.'); return; }
  await open(taskRoute);
  await visible(page.locator('main h1, main h2').first());
});
// Проверява дали след изход защитените страници на инспектора пренасочват към вход с правилния параметър next.
test('INS-36 logout invalidates access to inspector pages', async () => {
  await open('/reports/moderation/');
  await page.getByRole('button', { name: 'Sign out', exact: true }).click();
  for (const route of ['/reports/moderation/', '/repairs/assignments/', '/repairs/assignments/new/', '/repairs/contracts/']) {
    await page.goto(base + route);
    const url = new URL(page.url());
    assert.equal(url.pathname, '/accounts/login/');
    assert.equal(url.searchParams.get('next'), route);
    await visible(heading('Sign in'));
  }
});
