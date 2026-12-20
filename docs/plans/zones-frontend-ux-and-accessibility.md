# План за зонен редактор, карти, UX, достъпност и локализация

**Приоритет:** P1 / P2 (стабилност на зоните, JS поправки, достъпност WCAG AA и фронтенд сигурност).

Целта на този план е да отстрани функционалните бъгове в зонения редактор, публичната карта и статистиките, да направи интерфейса достъпен на мобилни устройства и съвместим с WCAG 2.1 AA, да въведе SRI и условия за строга CSP политика и да уеднакви локализацията (BG/EN) и валутното форматиране.

Този план допълва [плана за геоданните на Русе](ruse-geodata.md) и работи съвместно с [плана за производителност](performance-heatmap-and-database.md).

## Текущо състояние (установено в кода)

1. **Пропуски в зоните и статистиките.** `save_zone()` в [damages/zones.py](../../damages/zones.py) не забранява припокриващи се зони, проверява изпадналите сигнали *извън* `transaction.atomic()`, не проверява улиците в зоната, допуска редактиране на неактивни зони и превръща `{"name": null}` в `"None"`. В `patch_report_location()` ([0019_geodata_versioning.py](../../registry/migrations/0019_geodata_versioning.py)) `AND is_active` чупи производни сигнали (`estimates.confirm_finding`) след деактивиране на зона/улица, а `Zone.is_closed` не се проверява в тригера. `patch_delete_zone()` ([0013_close_and_purge_zones.py](../../registry/migrations/0013_close_and_purge_zones.py)) оставя осиротели S3 снимки и не преизчислява частично засегнати многопозиционни задачи. В [damages/statistics.py](../../damages/statistics.py) справките `zones()` и `zone()` не филтрират `is_active=True` и пропускат сигналите извън зони.
2. **JS бъгове и XSS рискове в картите и формите.** В [map.html](../../templates/damages/map.html) бутонът „Опитай отново“ (`#map-retry`) дублира маркери и редове в списъка и не презарежда `loadZones()`; налице е race condition между `load()` и `loadZones()` при `?zone=` + `?report=`; `esc()` не ескейпва кавички (`"`, `'`) за HTML атрибути. В [submit.html](../../templates/reports/submit.html) `canvas.toBlob` може да върне `null`, а `retakePhoto()` нулира `lastFix`. В [zone_editor.js](../../static/js/zone_editor.js) `largestRingOf()` избира част по брой върхове вместо по площ, бутонът „Затвори зоната вместо това“ не записва промяната автоматично, а `remove()` няма `>= 0` проверка при `splice()`. В [catalog.html](../../templates/damages/catalog.html) не-JSON отговор (изтекла сесия) се показва като мрежова грешка, а [damages/views.py](../../damages/views.py) винаги сваля статия Excel файл и изпълнява `bulk_update` без транзакция. В [stat_street.html](../../templates/damages/stat_street.html) `fitBounds` се вика без проверка `bounds.isValid()`.
3. **Мобилни екрани и WCAG 2.1 AA.** Таблиците в [home.html](../../templates/home.html), [register.html](../../templates/damages/register.html) и [catalog.html](../../templates/damages/catalog.html) нямат `data-label` атрибути, а при `<640px` [app.css](../../static/css/app.css) скрива `thead`. `--ink-faint` има контраст ~2.46:1 (под WCAG AA 4.5:1). Липсват Skip link в [base.html](../../templates/base.html), `<h1>` на няколко страници, клавиатурна навигация на ARIA табове и `aria-label` на картите. В [app.css](../../static/css/app.css) има дублирани противоречиви `@media (max-width: 860px)` правила.
4. **Фронтенд сигурност, архитектура и i18n.** Leaflet 1.9.4 от `unpkg.com` се зарежда без SRI (`integrity`) на 5 шаблона; [map.html](../../templates/damages/map.html) и [report.html](../../templates/damages/report.html) пропускат задължителния OpenStreetMap `attribution`; големите inline `<script>`/`<style>` блокове пречат на строга CSP политика; форматирането на EUR, `'bg'` в `localeCompare` ([zone_editor.js](../../static/js/zone_editor.js)) и `replace("\n", "\n")` в [locale/fill_bg.py](../../locale/fill_bg.py) имат несъответствия.

## Етап 1. Стабилизиране на зоните и статистиките

- **Защита при редакция и създаване на зони ([damages/zones.py](../../damages/zones.py), [0019_geodata_versioning.py](../../registry/migrations/0019_geodata_versioning.py)):**
  - В `save_zone()` забранявайте припокриване (`ST_Intersects` с площ > 0 / `ST_Overlaps`) с други активни зони.
  - Изпълнявайте проверките за изпаднали сигнали и улици вътре в `transaction.atomic()` с подходящо заключване, редактирайте само активни зони и валидирайте типа на `name` (без превръщане на `null` в `"None"`).
  - В `patch_report_location()` наложете `Zone.is_closed` за нови граждански сигнали, но позволявайте производни сигнали от `estimates.confirm_finding()` да преминават чисто, дори ако изходната зона/улица по-късно е деактивирана.
- **Пълно изчистване при изтриване на зона ([0013_close_and_purge_zones.py](../../registry/migrations/0013_close_and_purge_zones.py), [damages/zones.py](../../damages/zones.py)):**
  - При `delete_zone()` изтривайте и свързаните S3 обекти на изтритите сигнали/инспекции след успешната транзакция.
  - В `patch_delete_zone()` преизчислявайте статуса и `completed_at` на многопозиционни `RepairTask` задачи, които остават с по-малко позиции след изтриването.
- **Коректни справки по зони ([damages/statistics.py](../../damages/statistics.py)):**
  - Филтрирайте `is_active=True` в `zones()` и `zone()` за зоните и улиците и добавете отделен обобщен ред за сигналите извън регистрираните зони (`zone_id IS NULL`).

**Проверка за приемане (Етап 1).** Опит за запис на припокриващи се зони се отказва; при изтриване на зона не остават осиротели S3 файлове и заклещени задачи; справката по зони показва само активните зони плюс ред „Извън регистрираните зони“.

**Етапът е реализиран и проверен.**

## Етап 2. Поправки по JS картите и формите

- **Публична карта ([map.html](../../templates/damages/map.html)):**
  - Изчиствайте маркерите, слоевете и списъка преди презареждане в `load()`, презареждайте и `loadZones()` при `#map-retry` и отстранете race condition-а между `load()` и `loadZones()` при `?zone=` + `?report=`.
  - Оптимизирайте `setSelection()` до O(1) и използвайте `DocumentFragment` при рендериране на списъка.
  - Ескейпвайте `"` и `'` в `esc()` или изграждайте DOM елементите с `createElement`/`textContent`.
- **Подаване на сигнал и статистика на улица ([submit.html](../../templates/reports/submit.html), [stat_street.html](../../templates/damages/stat_street.html)):**
  - В `submit.html` проверявайте за `null` от `canvas.toBlob`, запазвайте последния валиден GPS fix (`lastFix`) при `retakePhoto()` и синхронизирайте праговете за качество с бекенда.
  - В `stat_street.html` проверявайте `if (bounds.isValid())` преди `map.fitBounds()`.
- **Зонен редактор и каталог ([zone_editor.js](../../static/js/zone_editor.js), [zones.js](../../static/js/zones.js), [catalog.html](../../templates/damages/catalog.html), [damages/views.py](../../damages/views.py), [register.html](../../templates/accounts/register.html)):**
  - В `zone_editor.js`: избирайте най-голямата част в `largestRingOf()` по геометрична площ, записвайте веднага (или потвърждавайте ясно) при „Затвори зоната вместо това“, добавете `>= 0` проверка преди `splice()`, не добавяйте невалидни правоъгълници в undo стека, блокирайте полетата по време на `saving` и добавете клиентски проверки за самопресичане и `MAX_POINTS`. В `zones.js` оправете премахването на `zoomend` listener-ите.
  - В `catalog.html` и `damages/views.py`: различавайте изтекла сесия (HTML отговор / 403) от мрежова грешка и показвайте точни валидационни съобщения; сервирайте актуалния `PriceBook` файл с коректен `404` при липса; обвийте `bulk_update` в `transaction.atomic()` с одит.
  - В [templates/accounts/register.html](../../templates/accounts/register.html) скривайте/показвайте фирмените полета динамично според избраната роля.

**Проверка за приемане (Етап 2).** Повторно натискане на Retry на картата не дублира маркери; преснимането при подаване не губи GPS координатите; редакторът на зони избира реалния най-голям полигон и не губи промяната при затваряне на зона.

**Етапът е реализиран и проверен.**

## Етап 3. Достъпност (WCAG AA) и мобилни екрани

- **Мобилни таблици и CSS ([home.html](../../templates/home.html), [register.html](../../templates/damages/register.html), [catalog.html](../../templates/damages/catalog.html), [app.css](../../static/css/app.css)):**
  - Добавете `data-label` на всички `<td>` елементи в `home.html`, `register.html` и липсващите колони в `catalog.html`.
  - Повишете контраста на `--ink-faint` до минимум 4.5:1 (WCAG AA), премахнете дублираните `@media (max-width: 860px)` блокове и заменете `100vh` с `100dvh` в зонения редактор.
- **Семантика и ARIA ([base.html](../../templates/base.html), шаблоните на `damages`, [_street_photo_preview.html](../../templates/damages/_street_photo_preview.html)):**
  - Добавете „Прескочи към основното съдържание“ (Skip link) в `base.html`.
  - Подредете йерархията на заглавията (`<h1>` на `map`, `register`, `catalog`, `report`; без прескачане от `<h1>` на `<h3>`).
  - Допълнете ARIA табовете с `role="tabpanel"`, `aria-controls` и навигация със стрелки; добавете `aria-label` на map контейнерите и `onerror`/loading индикатор за диалога в `_street_photo_preview.html`.

**Проверка за приемане (Етап 3).** Проверка за достъпност (axe / Chrome DevTools a11y) не отчита контрастни грешки или липсващи `<h1>`/ARIA атрибути; на екран с ширина 375 px всички таблици показват етикетите си коректно.

**Етапът е реализиран и проверен.**

## Етап 4. Фронтенд сигурност, архитектура и локализация

- **SRI, OSM атрибуция и подготовка за CSP ([base.html](../../templates/base.html), [map.html](../../templates/damages/map.html), [report.html](../../templates/damages/report.html), [heatmap.html](../../templates/damages/heatmap.html), [zone_editor.html](../../templates/damages/zone_editor.html), [stat_street.html](../../templates/damages/stat_street.html), [error.html](../../templates/error.html)):**
  - Добавете `integrity` (SRI) и `crossorigin` за Leaflet 1.9.4 на всички 5 шаблона с карти (или пакетирайте Leaflet и шрифта Inter локално в `static/`).
  - Добавете задължителния `attribution: '&copy; OpenStreetMap contributors'` в `map.html` и `report.html`, и `'noopener,noreferrer'` при `window.open` в `base.html`.
  - Изнасете големите inline `<script>` и `<style>` блокове във външни файлове в `static/` (премахвайки и ръчните `?v=` параметри, които пречат на `CompressedManifestStaticFilesStorage`), за да се въведе строг `Content-Security-Policy`.
- **Локализация и валутно форматиране ([zone_editor.js](../../static/js/zone_editor.js), [base.html](../../templates/base.html), [home.html](../../templates/home.html), [locale/fill_bg.py](../../locale/fill_bg.py)):**
  - Уеднаквете формата на EUR сумите (напр. `€ 12.00` или `12.00 €`) във всички шаблони и JS.
  - Използвайте `document.documentElement.lang` вместо хардкоднато `'bg'` в `zone_editor.js`, пренесете слогана в `base.html` през `{% trans %}`, оправете `.replace("\n", "\\n")` в `locale/fill_bg.py` и актуализирайте остарелия текст за CV функциите в `home.html`.

**Проверка за приемане (Етап 4).** Всички външни ресурси имат SRI или са локални; всяка Leaflet карта показва OpenStreetMap атрибуция; няма inline скриптове, блокирани от CSP; `fill_bg.py` и `compilemessages` минават чисто и валутният формат е единен на BG и EN.

**Етапът е реализиран и проверен.**

## Ред за реализация и критерии за приемане

| Етап | Основен резултат | Критерий за готовност |
| --- | --- | --- |
| 1. Зони и статистики | Забрана на припокриване, S3 чистене, коректни `zones`/`zone` справки | Тестовете в `damages/tests.py` потвърждават валидация и изчистване |
| 2. JS бъгове по карти и форми | Чист retry/GPS/catalog/editor UX и премахнат атрибутен DOM XSS | Ръчна/автоматична проверка на картата, подаването, каталога и редактора |
| 3. Достъпност и мобилни екрани | `data-label` навсякъде, WCAG AA контраст, Skip link, `<h1>`, ARIA | Мобилен преглед без счупени таблици и чист a11y одит |
| 4. Фронтенд сигурност и i18n | SRI/CSP-готови скриптове, OSM атрибуция, единно EUR форматиране | Всички страници зареждат чисто под CSP и без липсващи преводи |
