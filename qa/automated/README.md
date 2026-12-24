# PATCH staging QA

Автоматизирани E2E тестове с Playwright (Chromium) и `node:test`. Цел: https://patch-staging.up.railway.app/ — само staging, без записване на валидни сигнали или потребители. Регистрационният негативен тест изпраща празна форма и очаква отказ.

## Стартиране (Windows PowerShell / CMD)

1. Инсталирайте Node.js 22 или по-нова версия.
2. Отворете терминал в папката `patch-qa`.
3. Изпълнете:

```powershell
npm install
npx playwright install chromium
npm test
```

`npm run test:headed` – видим браузър; `npm run test:smoke` – само първият тест; `npm run test:report` – конзола и JUnit XML (`results.xml`). За един конкретен случай: `node --test --test-name-pattern=PATCH-05 tests/staging.test.cjs`.

За друг staging URL: `$env:BASE_URL='https://your-staging.example'` в PowerShell. По желание `BROWSER_EXECUTABLE` задава път към Chromium, но стандартната инсталация на Playwright е препоръчителна. `PLAYWRIGHT_MODULE` е само за специални среди с предварително инсталиран Playwright.

## Обхват

PATCH-01 Home; 02 register; 03 statistics; 04 heat-map; 05 map filter; 06 authentication guard; 07 empty login; 08 registration roles; 09 required fields; 10 BG/EN; 11 mobile navigation; 12 JavaScript page errors.

Допълнени PATCH-13–24: невалиден вход, формат на имейл, 404, запазване на език, Citizen вход и лични сигнали, празен сигнал, липсваща снимка, диагностична проверка на 2001 символа, известия, локализация на картата, мобилен формуляр и изход/контрол на достъпа. PATCH-22 е регресионен тест за наблюдаван непълен превод и може да се провали до поправката.

За PATCH-17–24 задайте тестовите данни в променливи на средата (не ги добавяйте в кода):

```powershell
$env:PATCH_EMAIL = Read-Host 'Citizen email'
$secret = Read-Host 'Citizen password' -AsSecureString
$env:PATCH_PASSWORD = [System.Net.NetworkCredential]::new('', $secret).Password
npm run test:report
Remove-Item Env:PATCH_PASSWORD
Remove-Item Env:PATCH_EMAIL
```

Без тези променливи Citizen сценарии се пропускат. Те изпращат само невалидни формуляри без снимка, не дават разрешение за камера/локация и не създават валидни записи. Резултатът от диагностиката на дължината не доказва, че може да се запише прекалено дълго описание.

Всяка проверка стартира в отделен browser context; тестовете са последователни. Не се прави натоварващо сканиране, HTTP API тестване без спецификация или реално създаване на акаунти.

## Реално изпълнение на 20.12.2026

Вграденият браузър потвърди публичните проверки и показа еднократна Railway грешка при мобилна навигация (виж Word отчета). Локалният автоматизиран PATCH-01 бе блокиран: първоначално липсваше очакваният Chromium, след задаване на наличния executable браузърът стартира, но `page.goto` завърши с `net::ERR_NAME_NOT_RESOLVED`. Това е ограничение на мрежовата среда, а не установен дефект на сайта. Целият локален автоматизиран пакет не е изпълнен; проверете го в среда с достъп до staging.

При нормално изпълнение `npm test` връща ненулев exit code при отказ. `npm run test:report` създава резултатите от вашето реално изпълнение, а не симулирани резултати.
