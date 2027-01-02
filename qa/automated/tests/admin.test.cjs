const { test, before, after, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const { randomUUID } = require('node:crypto');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const base = (process.env.BASE_URL || 'https://patch-staging.up.railway.app').replace(/\/$/, '');
let browser, context, page, state, ownId, otherRoleRoute, reportRoute, taskRoute;
const heading = name => page.getByRole('heading', { name, exact: true });
async function visible(locator) { await locator.waitFor({ state: 'visible' }); }
async function open(route) {
  const response = await page.goto(base + route, { waitUntil: 'domcontentloaded', timeout: 25000 });
  assert.equal(response.status(), 200, `GET ${route}`);
  assert.equal(new URL(page.url()).pathname, new URL(base + route).pathname, `Unexpected redirect: ${route}`);
  return response;
}
async function csrf() { return page.locator('[name=csrfmiddlewaretoken]').first().inputValue(); }
async function post(route, fields, token) {
  return page.request.post(base + route, {
    form: { ...(token ? { csrfmiddlewaretoken: token } : {}), ...fields },
    headers: { Referer: base + route, 'Accept-Language': 'en-US,en;q=0.9' }, maxRedirects: 0,
  });
}
async function jsonPost(route, data, token) {
  return page.request.post(base + route, {
    data, headers: { 'Content-Type': 'application/json', 'X-CSRFToken': token, Referer: base + route, 'Accept-Language': 'en-US,en;q=0.9' }, maxRedirects: 0,
  });
}
async function invalidForm(route, fields, messages) {
  await open(route);
  const response = await post(route, fields, await csrf());
  assert.equal(response.status(), 400, `Invalid POST ${route}`);
  const errors = await page.evaluate(html => [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('.errorlist li')].map(element => element.textContent), await response.text());
  for (const message of messages) assert.ok(errors.some(error => error.includes(message)), `Missing validation: ${message}; errors=${JSON.stringify(errors)}`);
}
async function zones() {
  const response = await page.request.get(base + '/damages/zones.geojson', { headers: { 'Cache-Control': 'no-cache' } });
  assert.equal(response.status(), 200);
  return (await response.json()).features;
}
before(async () => {
  assert.ok(process.env.PATCH_ADMIN_EMAIL && process.env.PATCH_ADMIN_PASSWORD, 'Set PATCH_ADMIN_EMAIL and PATCH_ADMIN_PASSWORD.');
  browser = await chromium.launch({ headless: process.env.HEADED !== '1', ...(process.env.BROWSER_EXECUTABLE ? { executablePath: process.env.BROWSER_EXECUTABLE } : {}) });
  const loginContext = await browser.newContext({ locale: 'en-US' });
  try {
    const loginPage = await loginContext.newPage();
    loginPage.setDefaultTimeout(10000);
    await loginPage.goto(base + '/accounts/login/', { timeout: 25000 });
    try {
      await loginPage.locator('[name=username]').fill(process.env.PATCH_ADMIN_EMAIL);
      await loginPage.locator('[name=password]').fill(process.env.PATCH_ADMIN_PASSWORD);
      await Promise.all([loginPage.waitForURL(url => url.pathname !== '/accounts/login/'), loginPage.getByRole('button', { name: 'Continue', exact: true }).click()]);
    } catch { throw new Error('Administrator login failed; check the account and staging availability.'); }
    state = await loginContext.storageState();
    assert.equal((await loginPage.locator('.account-text span').innerText()).trim(), 'Administrator', 'The supplied account must have the Administrator role.');
    const users = await loginPage.goto(base + '/accounts/users/');
    assert.equal(users.status(), 200);
    const ownRow = loginPage.locator('main table tbody tr').filter({ hasText: process.env.PATCH_ADMIN_EMAIL });
    assert.equal(await ownRow.count(), 1, 'Own account must be on the initial users page');
    const ownReports = await ownRow.locator('a.report-count-link').getAttribute('href');
    ownId = ownReports.match(/\/users\/([^/]+)\/reports\//)[1];
    const firstRole = loginPage.locator('form.role-form').first();
    if (await firstRole.count()) otherRoleRoute = await firstRole.getAttribute('action');
    console.log(`Fixture availability: visible accounts=${await loginPage.locator('main table tbody tr').count()}; pending role requests=${await loginPage.locator('.pending-card .request').count()}`);
    await loginPage.goto(base + '/reports/moderation/');
    const firstReport = loginPage.locator('a.review-card').first();
    if (await firstReport.count()) {
      const id = new URL(await firstReport.getAttribute('href'), base).searchParams.get('report');
      reportRoute = `/reports/registry/${id}/`;
    }
    await loginPage.goto(base + '/repairs/assignments/');
    const firstTask = loginPage.locator('.task-card h2 a').first();
    if (await firstTask.count()) taskRoute = await firstTask.getAttribute('href');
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
          assert.ok(token, 'Missing logout token');
          const logout = await cleanup.request.post(base + '/accounts/logout/', { form: { csrfmiddlewaretoken: token }, headers: { Referer: base + '/accounts/profile/' }, maxRedirects: 0 });
          assert.equal(logout.status(), 302);
        } else assert.equal(response.status(), 302);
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
    const directory = path.resolve(__dirname, '../test-results/admin');
    await fs.mkdir(directory, { recursive: true });
    await page.screenshot({ path: path.join(directory, t.name.replace(/[^a-zA-Z0-9-]/g, '_') + '.png'), fullPage: true }).catch(() => {});
  }
  await context?.close();
});

// Проверява ролята на администратора и видимостта на разрешените връзки в основното меню.
test('ADM-01 administrator navigation and role', async () => {
  await open('/accounts/users/');
  assert.equal((await page.locator('.account-text span').innerText()).trim(), 'Administrator');
  for (const route of ['/accounts/users/', '/reports/moderation/', '/repairs/assignments/']) await visible(page.locator(`nav.nav a[href="${route}"]`));
  for (const route of ['/repairs/available/', '/repairs/assignments/new/', '/reports/submit/']) assert.equal(await page.locator(`nav.nav a[href="${route}"]`).count(), 0);
});
const permitted = [
  ['ADM-02', '/accounts/users/', 'Accounts'], ['ADM-03', '/damages/zone-editor/', 'Zone editor'],
  ['ADM-04', '/damages/catalog/', 'Damage catalog'], ['ADM-05', '/repairs/contracts/', 'Contracts'],
  ['ADM-06', '/repairs/contracts/new/', 'New contract'], ['ADM-07', '/repairs/contractors/new/', 'New contractor'],
  ['ADM-08', '/reports/moderation/', 'Review'], ['ADM-09', '/repairs/assignments/', 'Repair tasks'],
  ['ADM-10', '/repairs/notifications/', 'Notifications'],
];
// Проверява за всеки разрешен адрес дали страницата се зарежда без пренасочване и съдържа очакваното заглавие.
for (const [id, route, title] of permitted) test(`${id} permitted page: ${route}`, async () => {
  await open(route);
  assert.equal(await heading(title).count(), 1);
});
// Проверява дали профилът показва имейла и администраторската роля, без полета за промяна на собствените права.
test('ADM-11 profile confirms administrator without a self role editor', async () => {
  await open('/accounts/profile/');
  assert.match(await page.locator('.profile-id').innerText(), /Administrator/);
  assert.equal(await page.locator('[name=email]').inputValue(), process.env.PATCH_ADMIN_EMAIL);
  assert.equal(await page.locator('main [name=role], main [name=is_superuser], main [name=is_staff]').count(), 0);
});
// Проверява дали менюто на профила предлага връзки към договорите, зоните, каталога и личните данни.
test('ADM-12 account menu exposes contracts zones catalog and profile', async () => {
  await open('/accounts/users/');
  await page.locator('.account-menu summary').click();
  for (const route of ['/accounts/profile/', '/repairs/contracts/', '/damages/zone-editor/', '/damages/catalog/']) await visible(page.locator(`.account-menu-links a[href="${route}"]`));
});
// При наличен втори профил проверява дали редакторът на ролята му предлага и четирите роли.
test('ADM-13 other account role editor lists all four roles', async t => {
  if (!otherRoleRoute) { t.skip('No second account exists.'); return; }
  await open('/accounts/users/');
  const roles = await page.locator(`form[action="${otherRoleRoute}"] select option`).evaluateAll(elements => elements.map(element => element.value));
  assert.deepEqual(roles.sort(), ['admin', 'citizen', 'contractor', 'municipal_official'].sort());
});
// Проверява дали администраторът няма контроли за промяна на ролята или блокиране на собствения профил.
test('ADM-14 own account has no role change or block controls', async () => {
  await open('/accounts/users/');
  const row = page.locator('main table tbody tr').filter({ hasText: process.env.PATCH_ADMIN_EMAIL });
  assert.equal(await row.locator('form.role-form, form[action$="/toggle-block/"]').count(), 0);
  assert.match(await row.innerText(), /Administrator/);
});
// Проверява дали сървърът отказва промяна на собствената роля дори със същата стойност и показва обяснение.
test('ADM-15 server rejects changing own role even to same admin role', async () => {
  await open('/accounts/users/');
  const response = await post(`/accounts/users/${ownId}/role/`, { role: 'admin' }, await csrf());
  assert.equal(response.status(), 302);
  await open('/accounts/users/');
  await visible(page.getByText('You cannot change your own role.', { exact: true }));
  assert.equal((await page.locator('.account-text span').innerText()).trim(), 'Administrator');
});
// При наличен втори профил проверява дали невалидната роля се отхвърля и запазената роля остава същата.
test('ADM-16 invalid role is rejected and other account remains unchanged', async t => {
  if (!otherRoleRoute) { t.skip('No second account exists.'); return; }
  await open('/accounts/users/');
  const select = page.locator(`form[action="${otherRoleRoute}"] select`);
  const previous = await select.inputValue();
  const response = await post(otherRoleRoute, { role: 'qa-invalid-role' }, await csrf());
  assert.equal(response.status(), 302);
  await open('/accounts/users/');
  assert.equal(await select.inputValue(), previous);
});
// Проверява дали администраторът може да отвори списъка със сигналите на собствения си профил.
test('ADM-17 administrator can open own account reports', async () => {
  await open(`/accounts/users/${ownId}/reports/`);
  assert.match(await page.locator('main').innerText(), /Reports by/);
});
// Проверява дали невалиден, нулев или прекалено голям номер на страница оставя списъка с профили достъпен и непразен.
test('ADM-18 users pagination handles invalid and out-of-range values', async () => {
  for (const value of ['not-a-number', '0', '999999']) {
    await open(`/accounts/users/?page=${value}`);
    await visible(heading('Accounts'));
    assert.ok(await page.locator('main table tbody tr').count() > 0);
  }
});
// Проверява превключването между договори и изпълнители и съответните връзки за създаване на нов запис.
test('ADM-19 contracts and contractors tabs navigate', async () => {
  await open('/repairs/contracts/');
  await page.locator('main nav a[href="?tab=contractors"]').click();
  await visible(page.getByRole('link', { name: 'New contractor', exact: true }));
  await page.locator('main nav a[href="?"]').click();
  await visible(page.getByRole('link', { name: 'New contract', exact: true }));
});
// Проверява дали разделите за ремонти включват заявките за нови дати и отбелязват избрания раздел като активен.
test('ADM-20 repair tabs include administrator date requests', async () => {
  await open('/repairs/assignments/');
  const links = await page.locator('.inbox-tabs a').evaluateAll(elements => elements.map(element => element.getAttribute('href')));
  assert.ok(links.includes('?tab=dates'));
  for (const href of links) {
    await page.locator(`.inbox-tabs a[href="${href}"]`).click();
    assert.equal(await page.locator(`.inbox-tabs a[href="${href}"]`).getAttribute('aria-current'), 'page');
    await visible(heading('Repair tasks'));
  }
});
// Проверява полетата за редакция на цени, първоначално неактивния бутон за запис и превключването към референтния ценоразпис.
test('ADM-21 catalog editor and reference price tab work', async () => {
  await open('/damages/catalog/');
  assert.ok(await page.locator('input[name^="custom-"]').count() > 0);
  assert.equal(await page.locator('#price-save').isDisabled(), true);
  await page.locator('#tab-prices').click();
  assert.equal(await page.locator('#tab-prices').getAttribute('aria-selected'), 'true');
  await visible(page.locator('#panel-prices'));
  await page.locator('#tab-catalog').click();
  await visible(page.locator('#panel-catalog'));
});
// Проверява дали отрицателна цена, прекомерна точност, надвишен размер и NaN се отхвърлят с HTTP 400, без промяна на запазената цена.
for (const [id, value] of [['ADM-22', '-1'], ['ADM-23', '1.234'], ['ADM-24', '100000000.00'], ['ADM-25', 'NaN']]) test(`${id} server rejects invalid catalog price: ${value}`, async () => {
  await open('/damages/catalog/');
  const input = page.locator('input[name^="custom-"]').first();
  const name = await input.getAttribute('name'), previous = await input.inputValue();
  const response = await post('/damages/catalog/', { [name]: value }, await csrf());
  assert.equal(response.status(), 400);
  assert.ok((await response.json()).error);
  await open('/damages/catalog/');
  assert.equal(await page.locator(`input[name="${name}"]`).inputValue(), previous);
});
// Проверява дали API за зони връща HTTP 400 с грешка при повреден JSON, масив или null вместо обект.
test('ADM-26 zone API rejects malformed and non-object JSON', async () => {
  await open('/damages/zone-editor/');
  for (const body of ['{', '[]', 'null']) {
    const response = await jsonPost('/damages/zone-editor/save/', body, await csrf());
    assert.equal(response.status(), 400);
    assert.ok((await response.json()).error);
  }
});
// Проверява дали API за зони отхвърля празно, прекалено дълго или нетекстово име с грешка за името.
test('ADM-27 zone API rejects empty long and non-string names', async () => {
  await open('/damages/zone-editor/');
  for (const name of ['', ' ', 'x'.repeat(101), 123, null]) {
    const response = await jsonPost('/damages/zone-editor/save/', { name }, await csrf());
    assert.equal(response.status(), 400);
    assert.match((await response.json()).error, /name/);
  }
});
// Проверява дали опитът за създаване на зона без контур връща HTTP 400 и обяснение за липсващата геометрия.
test('ADM-28 new zone requires an outline', async () => {
  await open('/damages/zone-editor/');
  const response = await jsonPost('/damages/zone-editor/save/', { name: 'QA INVALID no outline' }, await csrf());
  assert.equal(response.status(), 400);
  assert.match((await response.json()).error, /outline/);
});
// Проверява дали невалидни полигони с малко точки, пресичания, координати извън обхвата или над 2000 точки се отхвърлят.
test('ADM-29 zone API rejects short crossed out-of-range and oversized polygons', async () => {
  await open('/damages/zone-editor/');
  for (const points of [[], [[0, 0], [1, 0]], [[0, 0], [1, 1], [1, 0], [0, 1]], [[181, 0], [182, 0], [182, 1]], Array.from({ length: 2001 }, (_, index) => [index / 100000, 0])]) {
    const response = await jsonPost('/damages/zone-editor/save/', { name: 'QA INVALID polygon', points }, await csrf());
    assert.equal(response.status(), 400);
    assert.ok((await response.json()).error);
  }
});
// Проверява дали записването на зона без CSRF токен е забранено с HTTP 403.
test('ADM-30 zone save requires CSRF', async () => {
  const response = await page.request.post(base + '/damages/zone-editor/save/', { data: {}, headers: { Referer: base + '/damages/zone-editor/' } });
  assert.equal(response.status(), 403);
});
// Проверява дали адресите за промени по зони и профили отказват GET с HTTP 405 и посочват POST като разрешен метод.
test('ADM-31 mutation endpoints reject GET', async () => {
  for (const route of ['/damages/zone-editor/save/', '/damages/zone-editor/0/delete/', `/accounts/users/${ownId}/toggle-block/`, `/accounts/users/${ownId}/request/approve/`]) {
    const response = await page.request.get(base + route, { maxRedirects: 0 });
    assert.equal(response.status(), 405, `GET ${route}`);
    assert.match(response.headers().allow, /POST/);
  }
});
// Проверява дали празната форма за договор показва грешки за задължителните полета и липсващата категория.
test('ADM-32 server rejects empty contract', async () => {
  await invalidForm('/repairs/contracts/new/', {}, ['This field is required.', 'Select at least one category.']);
});
// Проверява дали договор с крайна дата преди началната се отхвърля със съответното съобщение.
test('ADM-33 server rejects reversed contract dates', async () => {
  await invalidForm('/repairs/contracts/new/', { valid_from: '2030-02-02', valid_until: '2030-02-01' }, ['Valid until must be on or after valid from.']);
});
// Проверява дали създаването на изпълнител без име на фирма се отхвърля като невалидно.
test('ADM-34 server rejects contractor without company name', async () => {
  await invalidForm('/repairs/contractors/new/', {}, ['This field is required.']);
});
// Проверява дали непознато решение по заявка за роля връща HTTP 400 и съобщение за невалидно решение.
test('ADM-35 invalid role request decision is rejected', async () => {
  await open('/accounts/users/');
  const response = await post(`/accounts/users/${ownId}/request/qa-invalid/`, {}, await csrf());
  assert.equal(response.status(), 400);
  assert.match(await response.text(), /Invalid decision/);
});
// Проверява ограничението за име, избора на правоъгълен контур и неактивния запис при незавършена зона.
test('ADM-36 zone drawing controls work without saving an unfinished shape', async () => {
  await open('/damages/zone-editor/');
  await page.locator('#zone-new').click();
  await visible(page.locator('#zone-form'));
  assert.equal(await page.locator('#zone-name').getAttribute('maxlength'), '100');
  assert.equal(await page.locator('#zone-save').isDisabled(), true);
  await page.locator('[data-shape=box]').click();
  assert.equal(await page.locator('[data-shape=box]').getAttribute('aria-pressed'), 'true');
  assert.equal(await page.locator('[data-shape=free]').getAttribute('aria-pressed'), 'false');
});
// При разрешени записи създава изолирана зона, проверява преименуване, затваряне, отваряне и потвърждение за изтриване, след което я почиства.
test('ADM-37 isolated zone create rename close reopen and cleanup', async t => {
  if (process.env.PATCH_ADMIN_ALLOW_ZONE_WRITES !== '1') { t.skip('Set PATCH_ADMIN_ALLOW_ZONE_WRITES=1 to create and delete one isolated test zone.'); return; }
  await open('/damages/zone-editor/');
  const token = await csrf(), baseline = await zones();
  const marker = `QA-ADMIN-${randomUUID()}`, renamed = `${marker}-renamed`;
  let createdId;
  try {
    const create = await jsonPost('/damages/zone-editor/save/', { name: marker, points: [[0, 0], [0.001, 0], [0.001, 0.001], [0, 0.001]], reports_closed: false }, token);
    assert.equal(create.status(), 200, `Create zone: ${await create.text()}`);
    const feature = (await create.json()).zone;
    createdId = feature.properties.id;
    assert.equal(feature.properties.name, marker);
    assert.ok(Number.isInteger(createdId));
    assert.ok((await zones()).some(zone => zone.properties.id === createdId));
    await open('/damages/zone-editor/');
    await visible(page.locator('#zone-list').getByText(marker, { exact: true }));
    const rename = await jsonPost('/damages/zone-editor/save/', { id: createdId, name: renamed, reports_closed: true }, token);
    assert.equal(rename.status(), 200);
    assert.equal((await rename.json()).zone.properties.name, renamed);
    assert.equal((await zones()).find(zone => zone.properties.id === createdId).properties.reports_closed, true);
    const wrongName = await jsonPost(`/damages/zone-editor/${createdId}/delete/`, { confirm_name: `${marker}-WRONG` }, token);
    assert.equal(wrongName.status(), 400, 'Wrong deletion confirmation must fail');
    assert.ok((await zones()).some(zone => zone.properties.id === createdId));
    const reopen = await jsonPost('/damages/zone-editor/save/', { id: createdId, name: renamed, reports_closed: false }, token);
    assert.equal(reopen.status(), 200);
    assert.equal((await zones()).find(zone => zone.properties.id === createdId).properties.reports_closed, false);
  } finally {
    // Discover by unique marker as well, so cleanup still works if a create response was lost.
    const fixtures = (await zones()).filter(zone => zone.properties.name === marker || zone.properties.name === renamed);
    for (const fixture of fixtures) {
      assert.ok(createdId === undefined || fixture.properties.id === createdId, 'Unexpected fixture ID; do not delete');
      const contents = await page.request.get(base + `/damages/zone-editor/${fixture.properties.id}/contents/`);
      assert.equal(contents.status(), 200);
      const counts = await contents.json();
      assert.ok(Object.values(counts).every(count => count === 0), `Test zone acquired contents; do not cascade-delete: ${JSON.stringify(counts)}`);
      // No confirm_name: the server must refuse if anything starts using this zone.
      const deleted = await jsonPost(`/damages/zone-editor/${fixture.properties.id}/delete/`, {}, token);
      assert.equal(deleted.status(), 200, `Cleanup failed for ${fixture.properties.name} (${fixture.properties.id})`);
      assert.equal((await deleted.json()).deleted, fixture.properties.id);
    }
    const remaining = await zones();
    assert.equal(remaining.some(zone => zone.properties.name.startsWith(marker)), false, 'Test zone remains');
    assert.deepEqual(remaining.filter(zone => zone.properties.id !== createdId), baseline, 'Existing zones changed');
    t.diagnostic('Isolated test zone removed; original public zone collection restored.');
  }
});
// Проверява дали българският език се запазва между профилите, редактора на зони и каталога и може да се смени обратно на английски.
test('ADM-38 BG and EN users zones and catalog localization persists', async () => {
  await open('/accounts/users/');
  await page.getByRole('button', { name: 'BG', exact: true }).click();
  await visible(heading('Профили'));
  await open('/damages/zone-editor/');
  await visible(heading('Редактор на зони'));
  assert.equal(await page.locator('html').getAttribute('lang'), 'bg');
  await open('/damages/catalog/');
  await visible(heading('Каталог на повредите'));
  await page.getByRole('button', { name: 'EN', exact: true }).click();
  await visible(heading('Damage catalog'));
});
// Проверява дали разделът за непрочетени известия задава правилния параметър в адреса и запазва страницата достъпна.
test('ADM-39 notifications unread tab', async () => {
  await open('/repairs/notifications/');
  await page.getByRole('link', { name: /^Unread\s*\d+/ }).click();
  assert.equal(new URL(page.url()).searchParams.get('show'), 'unread');
  await visible(heading('Notifications'));
});
// Проверява за всяка страница мобилното меню при 390 × 844 пиксела и липсата на хоризонтално преливане.
for (const [id, route] of [['ADM-40', '/accounts/users/'], ['ADM-41', '/damages/zone-editor/'], ['ADM-42', '/damages/catalog/'], ['ADM-43', '/repairs/assignments/'], ['ADM-44', '/accounts/profile/']]) test(`${id} mobile layout and administrator menu: ${route}`, async t => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open(route);
  await page.getByRole('button', { name: 'Menu', exact: true }).click();
  await visible(page.locator('nav.nav a[href="/accounts/users/"]'));
  await page.locator('nav.nav a[href="/accounts/users/"]').click();
  await visible(heading('Accounts'));
  await open(route);
  await page.evaluate(() => document.fonts.ready.then(() => null));
  const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: innerWidth }));
  if (widths.document > widths.viewport) {
    const elements = await page.locator('main *').evaluateAll(elements => elements.map(element => {
      const bounds = element.getBoundingClientRect();
      return { selector: `${element.tagName.toLowerCase()}${element.id ? '#' + element.id : ''}.${String(element.className)}`, right: Math.round(bounds.right), width: Math.round(bounds.width) };
    }).filter(element => element.right > innerWidth).slice(0, 12));
    t.diagnostic(JSON.stringify({ route, widths, elements }));
  }
  assert.ok(widths.document <= widths.viewport, `Horizontal overflow: ${JSON.stringify(widths)}`);
});
// Проверява дали разрешените администраторски страници се зареждат без необработени JavaScript грешки и HTTP отговори 5xx от приложението.
test('ADM-45 administrator pages have no uncaught JS errors or HTTP 5xx', async () => {
  const errors = [], serverErrors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => {
    if (response.status() >= 500 && new URL(response.url()).origin === new URL(base).origin) serverErrors.push(`${response.status()} ${new URL(response.url()).pathname}`);
  });
  for (const [, route] of permitted) { await open(route); await page.waitForLoadState('load'); }
  assert.deepEqual(errors, []);
  assert.deepEqual(serverErrors, []);
});
// Проверява дали ценоразписът се изтегля успешно като непразен XLSX файл.
test('ADM-46 price list download is available', async () => {
  const response = await page.request.get(base + '/damages/catalog/price-list/');
  assert.equal(response.status(), 200);
  assert.match(response.headers()['content-disposition'], /attachment;.*\.xlsx/i);
  assert.ok((await response.body()).length > 0);
});
// Проверява дали публичните зони връщат ETag и HTTP 304 при повторна заявка със същия If-None-Match.
test('ADM-47 public zones support conditional GET', async () => {
  const response = await page.request.get(base + '/damages/zones.geojson');
  assert.equal(response.status(), 200);
  const etag = response.headers().etag;
  assert.ok(etag);
  const unchanged = await page.request.get(base + '/damages/zones.geojson', { headers: { 'If-None-Match': etag } });
  assert.equal(unchanged.status(), 304);
});
// При наличен сигнал за модерация проверява дали администраторът може да отвори подробностите му.
test('ADM-48 existing moderation report detail opens for admin', async t => {
  if (!reportRoute) { t.skip('No pending report exists.'); return; }
  await open(reportRoute);
  await visible(page.locator('main h2').first());
});
// При налична ремонтна задача проверява дали администраторът може да отвори страницата с подробностите ѝ.
test('ADM-49 existing repair detail opens for admin', async t => {
  if (!taskRoute) { t.skip('No repair task exists.'); return; }
  await open(taskRoute);
  await visible(page.locator('main h1').first());
});
// Проверява дали GET и POST към възлагането за инспектори и наличната работа за изпълнители са забранени за администратора.
test('ADM-50 application admin is rejected from inspector-only assignment and contractor work', async () => {
  for (const route of ['/repairs/assignments/new/', '/repairs/available/']) {
    const response = await page.goto(base + route);
    assert.equal(response.status(), 403, `Role-specific GET ${route}`);
    const posted = await post(route, {}, await csrf());
    assert.equal(posted.status(), 403, `Role-specific POST ${route}`);
  }
});
// Проверява изтеглянето на ремонтите във всеки формат, името на файла и характерната структура на XLSX, CSV или PDF съдържанието.
for (const [id, format] of [['ADM-51', 'xlsx'], ['ADM-52', 'csv'], ['ADM-53', 'pdf']]) test(`${id} repair export downloads a ${format} file`, async () => {
  await open('/repairs/assignments/');
  const link = page.locator(`main a[href*="/repairs/assignments/export/"][href*="format=${format}"]`);
  assert.equal(await link.count(), 1);
  const response = await page.request.get(new URL(await link.getAttribute('href'), base).href);
  assert.equal(response.status(), 200, `Export ${format}`);
  assert.match(response.headers()['content-disposition'], new RegExp(`attachment;.*\\.${format}`, 'i'));
  const body = await response.body();
  assert.ok(body.length > 0);
  if (format === 'xlsx') {
    assert.equal(body.subarray(0, 4).toString('hex'), '504b0304', 'XLSX must be a ZIP container');
  } else if (format === 'pdf') {
    assert.match(response.headers()['content-type'], /application\/pdf/);
    assert.equal(body.subarray(0, 5).toString(), '%PDF-');
    assert.ok(body.subarray(-1024).toString().includes('%%EOF'));
  } else {
    const text = body.toString('utf8').replace(/^\uFEFF/, '');
    assert.doesNotMatch(text.trimStart(), /^<!doctype html|^<html/i);
    const header = text.split(/\r?\n/).find(line => line.trim() && !line.startsWith('sep='));
    assert.ok(header && header.split(/[;,\t]/).length >= 3, 'CSV must contain a structured header');
  }
});
// Проверява дали връзките за експорт във всички формати запазват избрания раздел със заявки за нови дати.
test('ADM-54 export menu preserves the selected repair tab', async () => {
  await open('/repairs/assignments/?tab=dates');
  await page.locator('main details').filter({ hasText: 'Export' }).locator('summary').click();
  for (const format of ['xlsx', 'csv', 'pdf']) {
    const link = page.locator(`main a[href*="/repairs/assignments/export/"][href*="format=${format}"]`);
    await visible(link);
    const url = new URL(await link.getAttribute('href'), base);
    assert.equal(url.searchParams.get('tab'), 'dates');
    assert.equal(url.searchParams.get('format'), format);
  }
});
// Проверява дали след изход защитените администраторски страници пренасочват към вход с правилния параметър next.
test('ADM-55 logout blocks administrator pages with correct next URL', async () => {
  await open('/accounts/users/');
  await page.getByRole('button', { name: 'Sign out', exact: true }).click();
  for (const route of ['/accounts/users/', '/damages/zone-editor/', '/damages/catalog/', '/repairs/contracts/']) {
    await page.goto(base + route);
    const url = new URL(page.url());
    assert.equal(url.pathname, '/accounts/login/');
    assert.equal(url.searchParams.get('next'), route);
    await visible(heading('Sign in'));
  }
});
