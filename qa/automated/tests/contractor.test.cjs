const { test, before, after, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const base = (process.env.BASE_URL || 'https://patch-staging.up.railway.app').replace(/\/$/, '');
let browser, context, page, state, reserveRoute, taskRoute, proofRoute;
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
async function post(route, fields, token) {
  return page.request.post(base + route, {
    form: { ...(token ? { csrfmiddlewaretoken: token } : {}), ...fields },
    headers: { Referer: base + route, 'Accept-Language': 'en-US,en;q=0.9' }, maxRedirects: 0,
  });
}
async function validation(route, fields, status, expected, minErrors = 1) {
  await open(route);
  const token = await page.locator('[name=csrfmiddlewaretoken]').first().inputValue();
  const response = await post(route, fields, token);
  assert.equal(response.status(), status, `Invalid POST ${route}`);
  const errors = await page.evaluate(html => {
    const document = new DOMParser().parseFromString(html, 'text/html');
    return [...document.querySelectorAll('.errorlist li')].map(element => element.textContent);
  }, await response.text());
  assert.ok(errors.length >= minErrors, `Expected at least ${minErrors} field errors, got ${errors.length}`);
  for (const message of expected)
    assert.ok(errors.some(error => error.includes(message)), `Missing validation: ${message}; errors=${JSON.stringify(errors)}`);
}
before(async () => {
  assert.ok(process.env.PATCH_CONTRACTOR_EMAIL && process.env.PATCH_CONTRACTOR_PASSWORD,
    'Set PATCH_CONTRACTOR_EMAIL and PATCH_CONTRACTOR_PASSWORD.');
  browser = await chromium.launch({
    headless: process.env.HEADED !== '1',
    ...(process.env.BROWSER_EXECUTABLE ? { executablePath: process.env.BROWSER_EXECUTABLE } : {}),
  });
  const loginContext = await browser.newContext({ locale: 'en-US' });
  try {
    const loginPage = await loginContext.newPage();
    loginPage.setDefaultTimeout(10000);
    await loginPage.goto(base + '/accounts/login/', { timeout: 25000 });
    try {
      await loginPage.locator('[name=username]').fill(process.env.PATCH_CONTRACTOR_EMAIL);
      await loginPage.locator('[name=password]').fill(process.env.PATCH_CONTRACTOR_PASSWORD);
      await Promise.all([
        loginPage.waitForURL(url => url.pathname !== '/accounts/login/'),
        loginPage.getByRole('button', { name: 'Continue', exact: true }).click(),
      ]);
    } catch { throw new Error('Contractor login failed; check the account and staging availability.'); }
    state = await loginContext.storageState();
    assert.equal((await loginPage.locator('.account-text span').innerText()).trim(), 'Contractor',
      'The supplied account must have the Contractor role.');
    const availableResponse = await loginPage.goto(base + '/repairs/available/');
    assert.equal(availableResponse.status(), 200, 'Contractor cannot open Available work');
    const firstReserve = loginPage.locator('a[href^="/repairs/assignments/reserve/"]').first();
    if (await firstReserve.count()) reserveRoute = await firstReserve.getAttribute('href');
    const availableCount = await loginPage.locator('.review-list .review-card').count();
    const tasksResponse = await loginPage.goto(base + '/repairs/assignments/');
    assert.equal(tasksResponse.status(), 200, 'Contractor cannot open My work');
    const firstTask = loginPage.locator('.task-card h2 a').first();
    if (await firstTask.count()) taskRoute = await firstTask.getAttribute('href');
    const firstProof = loginPage.locator('a[href*="/items/"][href$="/proof/"]').first();
    if (await firstProof.count()) proofRoute = await firstProof.getAttribute('href');
    console.log(`Fixture availability: available reports=${availableCount}; own tasks on first page=${await loginPage.locator('.task-card h2 a').count()}`);
    state = await loginContext.storageState();
  } finally { await loginContext.close(); }
});
after(async () => {
  try {
    if (browser && state) {
      const cleanup = await browser.newContext({ storageState: state });
      try {
        const response = await cleanup.request.get(base + '/accounts/profile/', { maxRedirects: 0 });
        if (response.status() === 200) {
          const token = (await response.text()).match(/name="csrfmiddlewaretoken"\s+value="([^"]+)"/)?.[1];
          assert.ok(token, 'Missing logout token during cleanup');
          const logout = await cleanup.request.post(base + '/accounts/logout/', {
            form: { csrfmiddlewaretoken: token }, headers: { Referer: base + '/accounts/profile/' }, maxRedirects: 0,
          });
          assert.equal(logout.status(), 302, 'Failed to close contractor session');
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
    const directory = path.resolve(__dirname, '../test-results/contractor');
    await fs.mkdir(directory, { recursive: true });
    await page.screenshot({ path: path.join(directory, t.name.replace(/[^a-zA-Z0-9-]/g, '_') + '.png'), fullPage: true }).catch(() => {});
  }
  await context?.close();
});

// Проверява ролята на изпълнителя и видимостта на връзките за работа в основното меню.
test('CTR-01 contractor role and navigation', async () => {
  await open('/repairs/available/');
  assert.equal((await page.locator('.account-text span').innerText()).trim(), 'Contractor');
  for (const route of ['/repairs/available/', '/repairs/assignments/'])
    await visible(page.locator(`nav.nav a[href="${route}"]`));
  for (const route of ['/reports/moderation/', '/repairs/assignments/new/', '/accounts/users/', '/reports/submit/'])
    assert.equal(await page.locator(`nav.nav a[href="${route}"]`).count(), 0);
});
// Проверява данните в профила на изпълнителя, забранената промяна на фирменото име и липсата на полета за административни права.
test('CTR-02 contractor profile and disabled company name', async () => {
  await open('/accounts/profile/');
  await visible(heading('Contractor profile'));
  assert.match(await page.locator('.profile-id').innerText(), /Contractor/);
  assert.equal(await page.locator('[name=email]').inputValue(), process.env.PATCH_CONTRACTOR_EMAIL);
  assert.equal(await page.locator('[name=company_name]').isDisabled(), true);
  assert.ok((await page.locator('[name=company_name]').inputValue()).trim().length > 0);
  for (const name of ['license_number', 'address', 'notes']) await visible(page.locator(`[name=${name}]`));
  assert.equal(await page.locator('main [name=role], main [name=is_superuser], main [name=is_staff], main [name=contractor]').count(), 0);
});
const permitted = [
  ['CTR-03', '/repairs/available/', 'Available work'],
  ['CTR-04', '/repairs/assignments/', 'My work'],
  ['CTR-05', '/repairs/notifications/', 'Notifications'],
  ['CTR-06', '/damages/map/', 'Public damage map'],
  ['CTR-07', '/damages/register/', 'Public damage register'],
];
// Проверява разрешените страници и заглавията им, включително съобщенията при липса на налична или възложена работа.
for (const [id, route, title] of permitted) test(`${id} permitted page: ${route}`, async () => {
  await open(route);
  await visible(heading(title));
  if (route === '/repairs/available/' && !(await page.locator('.review-list .review-card').count()))
    await visible(page.getByText('Nothing to pick up right now. New damage shows up here once an inspector verifies it.', { exact: true }));
  if (route === '/repairs/assignments/' && !(await page.locator('.task-card').count()))
    await visible(page.getByText('Nothing here.', { exact: true }));
});
const forbidden = [
  ['CTR-08', '/reports/moderation/'], ['CTR-09', '/repairs/assignments/new/'],
  ['CTR-10', '/repairs/contracts/'], ['CTR-11', '/repairs/contracts/new/'],
  ['CTR-12', '/repairs/contractors/new/'], ['CTR-13', '/accounts/users/'],
  ['CTR-14', '/damages/zone-editor/'], ['CTR-15', '/damages/catalog/'],
  ['CTR-16', '/damages/catalog/price-list/'],
];
// Проверява дали директният достъп до всеки забранен адрес връща HTTP 403 на същия адрес.
for (const [id, route] of forbidden) test(`${id} server forbids direct URL: ${route}`, async () => {
  const response = await page.goto(base + route);
  assert.equal(response.status(), 403, `Contractor must not open ${route}`);
  assert.equal(new URL(page.url()).pathname, route);
});
// Проверява дали отварянето на гражданската форма за сигнал пренасочва изпълнителя към наличната работа.
test('CTR-17 citizen submission redirects contractor to available work', async () => {
  const response = await page.goto(base + '/reports/submit/');
  assert.equal(response.status(), 200);
  assert.equal(new URL(page.url()).pathname, '/repairs/available/');
  await visible(heading('Available work'));
});
// Проверява дали POST към подаването на сигнал пренасочва изпълнителя към наличната работа.
test('CTR-18 server redirects contractor report POST without creating a report', async () => {
  await open('/repairs/available/');
  const token = await page.locator('[name=csrfmiddlewaretoken]').first().inputValue();
  const response = await post('/reports/submit/', {}, token);
  assert.equal(response.status(), 302);
  assert.equal(new URL(response.headers().location, base).pathname, '/repairs/available/');
});
// Проверява шестте раздела за работа, активния раздел и параметрите в адреса, както и липсата на администраторския раздел за дати.
test('CTR-19 work tabs preserve selection', async () => {
  await open('/repairs/assignments/');
  const tabs = await page.locator('.inbox-tabs a').evaluateAll(elements => elements.map(element => element.getAttribute('href')));
  assert.equal(tabs.length, 6);
  for (const href of tabs) {
    await page.locator(`.inbox-tabs a[href="${href}"]`).click();
    await visible(heading('My work'));
    assert.equal(new URL(page.url()).search, href);
    assert.equal(await page.locator(`.inbox-tabs a[href="${href}"]`).getAttribute('aria-current'), 'page');
  }
  assert.equal(await page.locator('.inbox-tabs a[href="?tab=dates"]').count(), 0);
});
// Проверява дали непознат раздел за работа активира раздела с всички задачи.
test('CTR-20 unknown work tab falls back to All', async () => {
  await open('/repairs/assignments/?tab=qa-nonexistent');
  assert.equal(await page.locator('.inbox-tabs a[aria-current=page]').getAttribute('href'), '?tab=all');
});
// Проверява дали четирите статистики в профила отварят правилните раздели за етапите на работа.
test('CTR-21 profile statistics link to work stages', async () => {
  await open('/accounts/profile/');
  const routes = await page.locator('.profile-stat').evaluateAll(elements => elements.map(element => element.getAttribute('href')));
  assert.equal(routes.length, 4);
  for (const stage of ['reserved', 'progress', 'check', 'done']) {
    const route = `/repairs/assignments/?tab=${stage}`;
    assert.ok(routes.includes(route), `Missing statistics link for ${stage}`);
    await open(route);
    assert.equal(await page.locator('.inbox-tabs a[aria-current=page]').getAttribute('href'), `?tab=${stage}`);
  }
});
// Проверява превключването между всички и непрочетени известия, параметъра show и активния раздел.
test('CTR-22 notifications all and unread tabs', async () => {
  await open('/repairs/notifications/');
  await page.getByRole('link', { name: /^Unread\s*\d+/ }).click();
  assert.equal(new URL(page.url()).searchParams.get('show'), 'unread');
  assert.equal(await page.locator('.inbox-tabs a[href="?show=unread"]').getAttribute('aria-current'), 'page');
  await page.locator('.inbox-tabs a[href="?"]').click();
  assert.equal(new URL(page.url()).searchParams.has('show'), false);
  await visible(heading('Notifications'));
});
// Проверява дали менюто на изпълнителя съдържа профила и скрива връзките за договори, зони и каталог.
test('CTR-23 account menu exposes profile and hides administrative links', async () => {
  await open('/repairs/available/');
  await page.locator('.account-menu summary').click();
  await visible(page.locator('.account-menu-links a[href="/accounts/profile/"]'));
  for (const route of ['/repairs/contracts/', '/damages/zone-editor/', '/damages/catalog/'])
    assert.equal(await page.locator(`.account-menu-links a[href="${route}"]`).count(), 0);
});
// Проверява дали дори с валиден CSRF токен изпълнителят получава HTTP 403 при опит за създаване на задачи, договори, фирми или редакция на цени.
test('CTR-24 valid-CSRF POST cannot create assignments firms contracts or edit catalog', async () => {
  await open('/accounts/profile/');
  const token = await page.locator('[name=csrfmiddlewaretoken]').first().inputValue();
  for (const route of ['/repairs/assignments/new/', '/repairs/contracts/new/', '/repairs/contractors/new/', '/damages/catalog/']) {
    const response = await post(route, {}, token);
    assert.equal(response.status(), 403, `Role protection failed for POST ${route}`);
  }
});
// Проверява дали започването и освобождаването на задача и маркирането на известия отказват GET и изискват POST.
test('CTR-25 state-changing routes reject GET', async () => {
  const nonexistent = '00000000-0000-4000-8000-000000000001';
  for (const route of [`/repairs/assignments/${nonexistent}/start/`, `/repairs/assignments/${nonexistent}/release/`, '/repairs/notifications/read-all/']) {
    const response = await page.request.get(base + route, { maxRedirects: 0 });
    assert.equal(response.status(), 405, `GET must not mutate ${route}`);
    assert.match(response.headers().allow, /POST/);
  }
});
// Проверява дали POST към профила без CSRF токен се отхвърля с HTTP 403.
test('CTR-26 profile POST requires a CSRF token', async () => {
  const response = await post('/accounts/profile/', { form: 'details' });
  assert.equal(response.status(), 403);
});
// Проверява дали празните лични данни показват грешки и запазват съхранените име и имейл.
test('CTR-27 server rejects empty account details and preserves stored values', async () => {
  await open('/accounts/profile/');
  const savedName = await page.locator('[name=full_name]').inputValue();
  await validation('/accounts/profile/', { form: 'details' }, 200, ['This field is required.'], 2);
  await open('/accounts/profile/');
  assert.equal(await page.locator('[name=full_name]').inputValue(), savedName);
  assert.equal(await page.locator('[name=email]').inputValue(), process.env.PATCH_CONTRACTOR_EMAIL);
});
// Проверява дали празната форма за промяна на парола показва грешка за всяко от трите задължителни полета.
test('CTR-28 server rejects empty password change', async () => {
  await validation('/accounts/profile/', { form: 'password' }, 200, ['This field is required.'], 3);
});
// Проверява ограниченията за дължина на лиценза и адреса и запазването на фирмените данни след невалидна заявка.
test('CTR-29 server validates contractor profile length and preserves values', async () => {
  await open('/accounts/profile/');
  const saved = {};
  for (const name of ['company_name', 'license_number', 'address', 'notes']) saved[name] = await page.locator(`[name=${name}]`).inputValue();
  await validation('/accounts/profile/', { form: 'contractor', license_number: 'x'.repeat(81), address: 'x'.repeat(256) },
    200, ['Ensure this value has at most 80 characters', 'Ensure this value has at most 255 characters'], 2);
  await open('/accounts/profile/');
  for (const [name, value] of Object.entries(saved)) assert.equal(await page.locator(`[name=${name}]`).inputValue(), value, `${name} unexpectedly changed`);
});
// Проверява превода на ролята и страниците за работа и известия, запазването на българския език и връщането към английски.
test('CTR-30 BG and EN contractor localization persists', async () => {
  await open('/repairs/available/');
  await page.getByRole('button', { name: 'BG', exact: true }).click();
  await visible(heading('Налична работа'));
  assert.equal((await page.locator('.account-text span').innerText()).trim(), 'Изпълнител');
  await page.locator('nav.nav a[href="/repairs/assignments/"]').click();
  await visible(heading('Моята работа'));
  assert.equal(await page.locator('html').getAttribute('lang'), 'bg');
  await open('/repairs/notifications/');
  await visible(heading('Известия'));
  await page.getByRole('button', { name: 'EN', exact: true }).click();
  await visible(heading('Notifications'));
});
// Проверява мобилната навигация към личната работа и липсата на хоризонтално преливане при 390 × 844 пиксела.
for (const [id, route] of [
  ['CTR-31', '/repairs/available/'], ['CTR-32', '/repairs/assignments/'], ['CTR-33', '/accounts/profile/'],
]) test(`${id} mobile layout and contractor navigation: ${route}`, async t => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(route);
  await page.getByRole('button', { name: 'Menu', exact: true }).click();
  const work = page.locator('nav.nav a[href="/repairs/assignments/"]');
  await visible(work);
  await work.click();
  await visible(heading('My work'));
  await open(route);
  await page.evaluate(() => document.fonts.ready.then(() => null));
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: innerWidth }));
  if (widths.document > widths.viewport) {
    const overflow = await page.locator('.inbox-tabs, .inbox-tabs a, .profile-stats, .profile-stat').evaluateAll(elements =>
      elements.map(element => {
        const bounds = element.getBoundingClientRect();
        return { selector: `${element.tagName.toLowerCase()}.${element.className}`, left: Math.round(bounds.left), right: Math.round(bounds.right), width: Math.round(bounds.width) };
      }).filter(bounds => bounds.right > innerWidth));
    t.diagnostic(JSON.stringify({ route, widths, overflow }));
  }
  assert.ok(widths.document <= widths.viewport, `Horizontal overflow: ${JSON.stringify(widths)}`);
});
// Проверява дали достъпните страници на изпълнителя се зареждат без необработени JavaScript грешки и HTTP отговори 5xx от приложението.
test('CTR-34 contractor pages have no uncaught JS errors or HTTP 5xx', async () => {
  const errors = [], serverErrors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => {
    if (response.status() >= 500 && new URL(response.url()).origin === new URL(base).origin)
      serverErrors.push(`${response.status()} ${new URL(response.url()).pathname}`);
  });
  for (const route of [...permitted.map(entry => entry[1]), '/accounts/profile/']) {
    await open(route);
    await page.waitForLoadState('load');
  }
  assert.deepEqual(errors, []);
  assert.deepEqual(serverErrors, []);
});
// При наличен потвърден сигнал проверява дали формата за резервиране показва начална и крайна дата за приключване.
test('CTR-35 available report reservation form opens', async t => {
  if (!reserveRoute) { t.skip('No available verified report exists.'); return; }
  await open(reserveRoute);
  await visible(heading('When do you expect to finish?'));
  for (const name of ['finish_from', 'finish_to']) await visible(page.locator(`[name=${name}]`));
});
// При наличен сигнал за резервиране проверява дали липсващи или обърнати дати се отхвърлят с HTTP 400 и съответните съобщения.
test('CTR-36 server rejects reservation with missing or reversed dates', async t => {
  if (!reserveRoute) { t.skip('No available verified report exists for reservation validation.'); return; }
  await validation(reserveRoute, {}, 400, ['This field is required.'], 2);
  const year = new Date().getUTCFullYear() + 1;
  await validation(reserveRoute, { finish_from: `${year}-02-02`, finish_to: `${year}-02-01` }, 400, ["The second date can't be before the first."]);
});
// При собствена задача проверява дали действията за редакция и отмяна от инспектор са скрити и директните им адреси връщат HTTP 403.
test('CTR-37 own repair detail hides inspector revision and cancellation', async t => {
  if (!taskRoute) { t.skip('No own repair task exists.'); return; }
  await open(taskRoute);
  await visible(page.locator('main h1').first());
  assert.equal(await page.locator('main a[href="?action=revise"], main a[href="?action=cancel"]').count(), 0);
  for (const action of ['revise', 'cancel']) {
    const response = await page.request.get(base + taskRoute + `?action=${action}`);
    assert.equal(response.status(), 403, 'Contractor must not use inspector task actions');
  }
});
// При задача в изпълнение проверява дали предаването на ремонт без снимка и бележка връща грешки за двете полета.
test('CTR-38 finished repair proof rejects missing photo and note', async t => {
  if (!proofRoute) { t.skip('No in-progress task item exists that can accept proof.'); return; }
  await validation(proofRoute, {}, 400, ['This field is required.'], 2);
});
// При зададен идентификатор на съществуваща задача на друга фирма проверява дали изпълнителят получава HTTP 404.
test('CTR-39 known existing other-contractor task is inaccessible', async t => {
  const id = process.env.PATCH_OTHER_CONTRACTOR_TASK_ID;
  if (!id) { t.skip('Set PATCH_OTHER_CONTRACTOR_TASK_ID to a confirmed existing task owned by a different test firm; a random UUID does not prove isolation.'); return; }
  assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
  assert.notEqual(taskRoute, `/repairs/assignments/${id}/`, 'Other-firm fixture must not be the discovered own task');
  const response = await page.request.get(base + `/repairs/assignments/${id}/`, { maxRedirects: 0 });
  assert.equal(response.status(), 404);
});
// Проверява дали след изход частните страници на изпълнителя пренасочват към вход с правилния параметър next.
test('CTR-40 logout blocks contractor private pages with correct next URL', async () => {
  await open('/repairs/available/');
  await page.getByRole('button', { name: 'Sign out', exact: true }).click();
  for (const route of ['/repairs/available/', '/repairs/assignments/', '/repairs/notifications/', '/accounts/profile/']) {
    await page.goto(base + route);
    const url = new URL(page.url());
    assert.equal(url.pathname, '/accounts/login/');
    assert.equal(url.searchParams.get('next'), route);
    await visible(heading('Sign in'));
  }
});
