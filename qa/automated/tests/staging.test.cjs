const { test, before, after, beforeEach, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const base = (
  process.env.BASE_URL || "https://patch-staging.up.railway.app"
).replace(/\/$/, "");
let browser, context, page;
before(async () => {
  browser = await chromium.launch({
    headless: process.env.HEADED !== "1",
    ...(process.env.BROWSER_EXECUTABLE
      ? { executablePath: process.env.BROWSER_EXECUTABLE }
      : {}),
  });
});
after(async () => {
  await browser?.close();
});
beforeEach(async () => {
  context = await browser.newContext({
    locale: "en-US",
    viewport: { width: 1440, height: 900 },
  });
  page = await context.newPage();
  page.setDefaultTimeout(10000);
});
afterEach(async () => {
  await context?.close();
});
async function open(route = "/") {
  const res = await page.goto(base + route, {
    waitUntil: "domcontentloaded",
    timeout: 20000,
  });
  assert.ok(res && res.status() < 400, `HTTP ${res?.status()} ${route}`);
}
async function visible(locator) {
  await locator.waitFor({ state: "visible" });
  assert.equal(await locator.isVisible(), true);
}
const heading = (name) => page.getByRole("heading", { name, exact: true });
const link = (name) => page.getByRole("link", { name, exact: true }).first();
const button = (name) => page.getByRole("button", { name, exact: true });
async function checked(locator) {
  assert.equal(await locator.isChecked(), true);
}
async function invalidEmail() {
  assert.equal(
    await page.getByLabel("Email:").evaluate((e) => e.validity.valid),
    false,
  );
}
// Проверява дали началната страница се зарежда и показва секциите за трите роли и последните сигнали.
test("PATCH-01 smoke: home and three roles", async () => {
  await open();
  await visible(heading("Inspect, register and repair the road network."));
  for (const name of [
    "For citizens",
    "For inspectors",
    "For contractors",
    "Latest reports",
  ])
    await visible(heading(name));
});
// Проверява навигацията към публичния регистър, правилния адрес и наличието на всички колони в таблицата.
test("PATCH-02 navigation: public register and columns", async () => {
  await open();
  await link("Damage register").click();
  await visible(heading("Public damage register"));
  assert.equal(new URL(page.url()).pathname, "/damages/register/");
  for (const name of [
    "Location",
    "Damages",
    "Priority",
    "Cost",
    "Status",
    "Submitted",
  ])
    await visible(page.getByRole("columnheader", { name, exact: true }));
});
// Проверява дали от регистъра може да се отвори статистиката по зони и секцията за време до първата реакция на изпълнител.
test("PATCH-03 navigation: zone statistics and response section", async () => {
  await open("/damages/register/");
  await link("Zone statistics").click();
  await visible(heading("Zone statistics"));
  await visible(heading("Time to first contractor response"));
});
// Проверява дали режимът за приоритет на топлинната карта се активира, предишният режим се деактивира и се показва критичният приоритет.
test("PATCH-04 functional: heat map priority mode", async () => {
  await open("/damages/statistics/");
  await link("Heat map").click();
  await visible(heading("Heat map"));
  await button("Priority").click();
  assert.equal(await button("Priority").getAttribute("aria-pressed"), "true");
  assert.equal(
    await button("Active damages").getAttribute("aria-pressed"),
    "false",
  );
  await visible(page.getByText("Critical", { exact: true }));
});
// Проверява дали филтърът за ремонтирани повреди се активира, променя параметъра в URL и запазва секцията с регистрирани проблеми.
test("PATCH-05 functional: public map repaired filter", async () => {
  await open("/damages/map/");
  await visible(heading("Public damage map"));
  const repaired = page.getByRole("button", { name: /^Repaired\s*\d+/ });
  await repaired.click();
  await page.waitForURL(/show=fixed/);
  assert.equal(await repaired.getAttribute("aria-pressed"), "true");
  await visible(heading("Registered problems"));
});
// Проверява дали посетител без вход се пренасочва към формата за вход при опит за подаване на сигнал, като се запазва целевият адрес.
test("PATCH-06 access control: anonymous report redirects to login", async () => {
  await open();
  await link("Submit a road report").click();
  await visible(heading("Sign in"));
  const url = new URL(page.url());
  assert.equal(url.pathname, "/accounts/login/");
  assert.equal(url.searchParams.get("next"), "/reports/submit/");
});
// Проверява дали празната форма за вход се отхвърля чрез валидацията на имейла и потребителят остава на страницата за вход.
test("PATCH-07 negative: empty login", async () => {
  await open("/accounts/login/");
  await button("Continue").click();
  await invalidEmail();
  assert.equal(new URL(page.url()).pathname, "/accounts/login/");
});
// Проверява дали регистрационната форма съдържа полетата за имейл, име и пароли и предлага точно трите очаквани роли.
test("PATCH-08 functional: registration fields and roles", async () => {
  await open("/accounts/register/");
  await visible(heading("Create a PATCH account"));
  for (const name of [
    "Email",
    "Full name",
    "Password",
    "Password confirmation",
  ])
    await visible(page.getByLabel(name, { exact: true }));
  const roles = await page.locator("#id_role option").allTextContents();
  assert.deepEqual(
    roles.map((x) => x.trim()),
    ["Citizen", "Contractor", "Inspector (needs admin approval)"],
  );
});
// Проверява дали празната регистрация се отхвърля и се показва съобщение за всяко от четирите задължителни полета.
test("PATCH-09 negative: empty registration rejected", async () => {
  await open("/accounts/register/");
  await button("Register").click();
  for (const id of [
    "id_email_error",
    "id_full_name_error",
    "id_password1_error",
    "id_password2_error",
  ]) {
    const el = page.locator("#" + id);
    await visible(el);
    assert.match(await el.innerText(), /This field is required/);
  }
  assert.equal(new URL(page.url()).pathname, "/accounts/register/");
});
// Проверява превключването между български и английски език чрез заглавието на началната страница и езиковия атрибут на HTML документа.
test("PATCH-10 localization: BG and EN", async () => {
  await open();
  await button("BG").click();
  await visible(
    heading("Проверявайте, регистрирайте и ремонтирайте пътната мрежа."),
  );
  assert.equal(await page.locator("html").getAttribute("lang"), "bg");
  await button("EN").click();
  await visible(heading("Inspect, register and repair the road network."));
  assert.equal(await page.locator("html").getAttribute("lang"), "en");
});
// Проверява дали при мобилен размер 390 × 844 пиксела менюто се отваря и позволява навигация до публичния регистър.
test("PATCH-11 responsive: mobile navigation", async () => {
  await page.setViewportSize({ width: 390, height: 844 });
  await open();
  await visible(heading("Inspect, register and repair the road network."));
  const menu = button("Menu");
  await visible(menu);
  await menu.click();
  await visible(link("Damage register"));
  await link("Damage register").click();
  await visible(heading("Public damage register"));
});
// Проверява дали при зареждане на началната страница до появата на последните сигнали възникват необработени JavaScript грешки.
test("PATCH-12 smoke: no uncaught application JS errors on home", async () => {
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await open();
  await visible(heading("Latest reports"));
  assert.deepEqual(errors, []);
});

// Допълнителни недеструктивни проверки: тестовете за подаване на сигнал използват непълни данни без снимка.

// Проверява дали невалидните данни за вход се отхвърлят с общо съобщение, без да се допуска успешен вход.
test("PATCH-13 negative: generic invalid login response", async () => {
  await open("/accounts/login/");
  await page.getByLabel("Email:").fill("qa-nonexistent@example.invalid");
  await page.getByLabel("Password:").fill("Invalid-QA-only-123");
  await button("Continue").click();
  await visible(page.getByText(/Please enter a correct email and password/));
  assert.equal(new URL(page.url()).pathname, "/accounts/login/");
});
// Проверява дали браузърът разпознава невалидния формат на имейла и потребителят остава на страницата за вход.
test("PATCH-14 negative: malformed email", async () => {
  await open("/accounts/login/");
  await page.getByLabel("Email:").fill("not-an-email");
  await button("Continue").click();
  assert.equal(
    await page.getByLabel("Email:").evaluate((e) => e.validity.typeMismatch),
    true,
  );
  assert.equal(new URL(page.url()).pathname, "/accounts/login/");
});
// Проверява дали несъществуващ адрес връща HTTP 404, разбираемо заглавие за грешката и връзка към началната страница.
test("PATCH-15 error handling: missing page", async () => {
  const res = await page.goto(base + "/qa-check-missing-page-20261218/", {
    waitUntil: "domcontentloaded",
  });
  assert.equal(res.status(), 404);
  await visible(heading("Page not found"));
  await visible(link("Go to the home page"));
});
// Проверява дали избраният български език се запазва при преминаване от публичния регистър към публичната карта.
test("PATCH-16 localization: language persists across navigation", async () => {
  await open("/damages/register/");
  await button("BG").click();
  await visible(heading("Публичен регистър на повредите"));
  await link("Публична карта").click();
  await visible(heading("Публична карта на повредите"));
  assert.equal(await page.locator("html").getAttribute("lang"), "bg");
});

const hasCredentials = Boolean(
  process.env.PATCH_EMAIL && process.env.PATCH_PASSWORD,
);
const authOptions = {
  skip: hasCredentials
    ? false
    : "Set PATCH_EMAIL and PATCH_PASSWORD for Citizen tests",
};
async function signIn(route = "/accounts/login/") {
  await open(route);
  await page.getByLabel("Email:").fill(process.env.PATCH_EMAIL);
  await page.getByLabel("Password:").fill(process.env.PATCH_PASSWORD);
  await button("Continue").click();
  await visible(button("Sign out"));
  await visible(link("My reports"));
}
async function reportForm() {
  await signIn();
  await link("Report damage").click();
  await visible(heading("Report road damage"));
}
async function noReport() {
  await link("My reports").click();
  await visible(heading("My reports"));
}
// Проверява дали гражданин с валидни данни за вход може да отвори страницата със собствените си сигнали.
test(
  "PATCH-17 auth: citizen signs in and opens reports",
  authOptions,
  async () => {
    await signIn();
    await noReport();
  },
);
// Проверява дали празният сигнал се отхвърля със съобщения за липсващ вид повреда и снимка и дали страницата с личните сигнали остава достъпна.
test("PATCH-18 negative: empty road report rejected", authOptions, async () => {
  await reportForm();
  await button("Submit report").click();
  const alert = page.getByRole("alert");
  await visible(alert);
  assert.match(await alert.innerText(), /Choose a damage type/);
  assert.match(await alert.innerText(), /Take a photo/);
  await noReport();
});
// Проверява дали сигнал с избран вид повреда, но без снимка, се отхвърля само поради липсващата снимка.
test(
  "PATCH-19 negative: damage type without photograph rejected",
  authOptions,
  async () => {
    await reportForm();
    await page.getByLabel("Damage type").selectOption({ label: "Pothole" });
    await button("Submit report").click();
    const alert = page.getByRole("alert");
    await visible(alert);
    assert.match(await alert.innerText(), /Take a photo/);
    assert.doesNotMatch(await alert.innerText(), /Choose a damage type/);
  },
);
// Диагностична проверка на границата от 2000 символа: въвежда 2001 символа, изпраща непълен сигнал без снимка и отчита дължината и съобщенията след отказа.
// Не доказва, че сървърът допуска запис на описание над разрешения максимум.
test(
  "PATCH-20 boundary diagnostic: 2001 char description without photo",
  authOptions,
  async () => {
    await reportForm();
    const desc = page.getByLabel("Description");
    assert.equal(await desc.getAttribute("maxlength"), "2000");
    await desc.fill("x".repeat(2001));
    await page.getByLabel("Damage type").selectOption({ label: "Pothole" });
    await button("Submit report").click();
    const alert = page.getByRole("alert");
    await visible(alert);
    assert.match(await alert.innerText(), /Take a photo/);
    console.log(
      "Description length after rejected submit:",
      (await desc.inputValue()).length,
      "; validation:",
      await alert.innerText(),
    );
  },
);
// Проверява дали филтърът за непрочетени известия променя параметъра в адреса и страницата с известия остава достъпна.
test(
  "PATCH-21 functional: unread notifications filter",
  authOptions,
  async () => {
    await signIn();
    await link("Notifications").click();
    await visible(heading("Notifications"));
    await page.getByRole("link", { name: /^Unread\s*\d+/ }).click();
    await page.waitForURL(/show=unread/);
    await visible(heading("Notifications"));
  },
);
// Проверява българския превод на формата за сигнал, съобщенията при празни полета и достъпните имена на бутоните за мащабиране на картата.
test(
  "PATCH-22 localization regression: report fields, errors and map zoom names",
  authOptions,
  async () => {
    await reportForm();
    await button("BG").click();
    await visible(heading("Сигнал за повреда на пътя"));
    await button("Подай сигнал").click();
    const alert = page.getByRole("alert");
    await visible(alert);
    assert.match(await alert.innerText(), /Изберете вид повреда/);
    assert.match(await alert.innerText(), /Снимайте повредата/);
    assert.equal(
      await page.getByRole("button", { name: "Zoom in", exact: true }).count(),
      0,
      "Map zoom accessibility name remains in English",
    );
    assert.equal(
      await page.getByRole("button", { name: "Zoom out", exact: true }).count(),
      0,
      "Map zoom accessibility name remains in English",
    );
  },
);
// Проверява дали гражданин може да отвори формата за сигнал през мобилното меню и дали страницата се побира в ширината на екрана без хоризонтално преливане.
test(
  "PATCH-23 responsive: mobile report form fits viewport",
  authOptions,
  async () => {
    await signIn();
    await page.setViewportSize({ width: 390, height: 844 });
    await button("Menu").click();
    await link("Report damage").click();
    await visible(heading("Report road damage"));
    await visible(page.getByLabel("Damage type"));
    assert.ok(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
      "Unexpected horizontal overflow",
    );
  },
);
// Проверява дали след изход защитените лични сигнали и известия изискват нов вход, включително при връщане назад, и дали параметърът next възстановява желаната страница.
test(
  "PATCH-24 access: logout blocks private reports and notifications; next works",
  authOptions,
  async () => {
    await signIn();
    await noReport();
    await button("Sign out").click();
    await visible(link("Sign in"));
    await page.goBack();
    await visible(heading("Sign in"));
    await open("/reports/mine/");
    await visible(heading("Sign in"));
    assert.equal(
      new URL(page.url()).searchParams.get("next"),
      "/reports/mine/",
    );
    await page.getByLabel("Email:").fill(process.env.PATCH_EMAIL);
    await page.getByLabel("Password:").fill(process.env.PATCH_PASSWORD);
    await button("Continue").click();
    await visible(heading("My reports"));
    await button("Sign out").click();
    await open("/repairs/notifications/");
    await visible(heading("Sign in"));
    assert.equal(
      new URL(page.url()).searchParams.get("next"),
      "/repairs/notifications/",
    );
  },
);
// Проверява границата на описанието и безопасната обработка на текстови payload-и без снимка, така че формулярът да не може да създаде валиден сигнал.
test(
  "PATCH-25 safe input: description limit and inert markup",
  authOptions,
  async () => {
    await reportForm();
    const desc = page.getByLabel("Description");
    assert.equal(await desc.getAttribute("maxlength"), "2000");
    for (const [requested, expected] of [
      [1999, 1999],
      [2000, 2000],
      [2001, 2000],
    ]) {
      await desc.fill("x".repeat(requested));
      assert.equal((await desc.inputValue()).length, expected);
    }
    const errors = [];
    const scriptsBefore = await page.locator("script").count();
    page.on("pageerror", (error) => errors.push(error.message));
    await desc.fill(
      "<script>window.__qaExecuted=true</script> <img src=x onerror=alert(1)> Здравей 🌍",
    );
    assert.equal(await page.locator("script").count(), scriptsBefore);
    assert.equal(await page.evaluate(() => window.__qaExecuted), undefined);
    await page.getByLabel("Damage type").selectOption({ label: "Pothole" });
    await button("Submit report").click();
    const alert = page.getByRole("alert");
    await visible(alert);
    assert.match(await alert.innerText(), /Take a photo/);
    assert.deepEqual(errors, []);
    await noReport();
  },
);
