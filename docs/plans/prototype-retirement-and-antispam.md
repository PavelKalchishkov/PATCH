# План за пенсиониране на прототипа, анти-спам и vision

**Приоритет:** P1 (с P0 елемент за възстановяване на анти-спама и дубликатите в `registry`).

Целта на този план е да премахне двойната архитектура в системата (стария `prototype_*` стек паралелно с активния `registry`), да пренесе липсващите работещи механизми (спам наказания, предупреждение за дубликати, „Преди/След“ сравнение) в `registry`, да засили анти-спам защитата и да подготви модула `vision` за реалния модел на данните.

Този план надгражда [плана за почистване](branding-cleanup-and-ruse-geodata.md) и работи съвместно с [плана за сигурност](security-hardening-and-media-safety.md).

## Текущо състояние (установено в кода)

1. **Анти-спамът и дубликатите не работят в реалния поток.** `submit_report()` ([reports/views.py](../../reports/views.py)) създава само `registry.models.RoadReport`, но `antispam.update_spam_strike()` ([reports/antispam.py](../../reports/antispam.py)) се вика единствено в стария `moderate_report()`. `antispam.nearby_open_reports()` търси в старата таблица `prototype_road_reports`, а `submit.html` ([submit.html](../../templates/reports/submit.html)) не извиква `/reports/nearby/`. Квотите са само на ниво потребител без IP ограничение и без изискване за потвърден имейл (`email_verified=True`), което позволява неограничен спам чрез нови регистрации.
2. **Паралелен прототипен стек в модели, изгледи и админ.** В `reports`, `damages` и `repairs` продължават да са активни старите модели (`prototype_road_reports`, `prototype_damage_catalog`, `prototype_repair_tasks` и др.), дублирани регистрации в `/admin/` ([reports/admin.py](../../reports/admin.py), [damages/admin.py](../../damages/admin.py), [repairs/admin.py](../../repairs/admin.py)), 8 от 9 view-та в [repairs/views.py](../../repairs/views.py), стари маршрути в [reports/views.py](../../reports/views.py), неизползван [reports/geocode.py](../../reports/geocode.py), `damages/signals.py` и `damages/services.py`.
3. **Незащитено обслужване на `/media/` и широки DB права.** [PATCH/urls.py](../../PATCH/urls.py) сервира целия `MEDIA_ROOT` публично дори при `DEBUG=False`, а [0006_site_access.py](../../registry/migrations/0006_site_access.py) дава на `patch_app` пълни `DELETE` права върху `django_admin_log`, `users_groups`, `users_user_permissions` и старите `prototype_*` таблици.
4. **Модулът `vision` сочи към стария прототип.** `VisionJob.report` ([vision/models.py](../../vision/models.py)) е свързан с `reports.models.RoadReport` вместо с `registry.models.RoadReport`, а [vision/pipeline.py](../../vision/pipeline.py) пуска `threading.Thread(..., daemon=True)` вътре в Gunicorn процеса.

## Етап 1. Пренасяне на липсващите функции в `registry`

- **Спам наказания в модерацията на `registry` ([reports/antispam.py](../../reports/antispam.py), [reports/views.py](../../reports/views.py), [registry/models.py](../../registry/models.py)):**
  - Добавете ясна възможност при отхвърляне на `registry.RoadReport` сигналът да се маркира като спам (с подходящо поле/флаг и исторически запис) и да увеличава `user.spam_strikes`, така че `SPAM_STRIKE_LIMIT` реално да спира нарушителите.
- **Предупреждение за близки дубликати при подаване ([reports/antispam.py](../../reports/antispam.py), [reports/views.py](../../reports/views.py), [submit.html](../../templates/reports/submit.html)):**
  - Пренапишете `nearby_open_reports()` да търси активни `registry.RoadReport` сигнали в радиус чрез PostGIS индекса `report_location_metres`.
  - Показвайте предупреждение в екрана за подаване, когато наблизо вече има отворен сигнал, за да намалите повторните сигнали.
- **„Преди/След“ и администраторско премахване за `registry`:**
  - Реализирайте екран за сравнение „Преди/След“ върху `registry.RoadReport` и приетите контролни/ремонтни снимки (само при сигурни/анонимизирани публични изображения) и контролиран администраторски поток за архивиране/премахване на невалидни сигнали.

**Проверка за приемане (Етап 1).** Отхвърлянето на спам сигнал в `registry` увеличава `spam_strikes` и на третия опит блокира подаването; при подаване на сигнал до съществуващ отворен сигнал потребителят вижда предупреждение. **Етапът е реализиран и проверен.**

## Етап 2. Засилен анти-спам и защита на регистрацията

- **IP rate limiting и надеждно засичане на клиентски IP ([reports/antispam.py](../../reports/antispam.py)):**
  - Добавете ограничение на броя заявки по IP адрес (с коректно четене на доверен proxy хедър на Railway) в допълнение към дневната/часовата квота на потребител.
  - Използвайте споделения `CACHES` backend (от [плана за сигурност](security-hardening-and-media-safety.md)).
- **Изискване за верифициран имейл и защита на Auth формите ([reports/views.py](../../reports/views.py), [accounts/views.py](../../accounts/views.py)):**
  - Изисквайте `email_verified=True` (или силно ограничена квота от 1 сигнал) за непотвърдени акаунти при подаване на сигнал.
  - Добавете rate limiting за неуспешни опити за вход (`accounts:login`) и масови регистрации (`accounts:register`).

**Проверка за приемане (Етап 2).** Поредица от регистрации и подавания от един IP с нови акаунти се ограничава автоматично; неверифициран акаунт не може да заобикаля дневната квота. **Етапът е реализиран и проверен.**

## Етап 3. Премахване на прототипния стек и мъртвия код

- **Премахване на старите изгледи, маршрути, шаблони и услуги:**
  - Премахнете 8-те остарели view-та и маршрута в [repairs/views.py](../../repairs/views.py) / [repairs/urls.py](../../repairs/urls.py), [repairs/services.py](../../repairs/services.py), 5-те стари шаблона в `templates/repairs/` и линка „Prototype repair tasks“ в [assignments.html](../../templates/repairs/assignments.html).
  - Премахнете остарелите маршрути в [reports/views.py](../../reports/views.py) (`nearby`, `confirm`, `vote`, `moderate`, `detail`, `delete`, `admin_delete`, `before_after`, `registry_verify` — след замяната им в Етап 1), [reports/services.py](../../reports/services.py) и напълно неизползвания [reports/geocode.py](../../reports/geocode.py).
  - Премахнете [damages/signals.py](../../damages/signals.py), [damages/services.py](../../damages/services.py), `override_priority` в [damages/views.py](../../damages/views.py) и пълненето на `prototype_damage_catalog` в [seed_patch.py](../../damages/management/commands/seed_patch.py).
- **Изчистване на `/admin/`, `/media/` и DB правата:**
  - Премахнете регистрациите на прототипни модели от [reports/admin.py](../../reports/admin.py), [damages/admin.py](../../damages/admin.py) и [repairs/admin.py](../../repairs/admin.py), така че `/admin/` да показва единствено `registry/admin.py`.
  - Премахнете публичното сервиране на `/media/` при `DEBUG=False` в [PATCH/urls.py](../../PATCH/urls.py).
  - В нова миграция ограничете прекомерните права на `patch_app` ([0006_site_access.py](../../registry/migrations/0006_site_access.py)) — отнемете `DELETE` върху `django_admin_log`, `users_groups`, `users_user_permissions` и старите `prototype_*` таблици.
  - Планирайте окончателното премахване на `prototype_*` таблиците и `ContractorProfile`/`ContractorTeam` ([accounts/models.py](../../accounts/models.py)) след обновяване на базовата миграция за `check_roundtrip`.

**Проверка за приемане (Етап 3).** В `/admin/` има само по един раздел за каталог и задачи; старите прототипни URL-и връщат 404; `/media/` не е достъпен без `DEBUG=True`; `check_upgrade` и целият тестов пакет минават чисто. **Етапът е реализиран и проверен.**

## Етап 4. Подготовка на `vision` за `registry`

- **Свързване с `registry.RoadReport` ([vision/models.py](../../vision/models.py)):**
  - Мигрирайте `VisionJob.report` към `registry.models.RoadReport` (след пенсиониране на прототипния `RoadReport`).
- **Надежден фонов worker ([vision/pipeline.py](../../vision/pipeline.py)):**
  - Заменете `threading.Thread(..., daemon=True)` с устойчива фонова опашка/worker процес (напр. management команда/worker или задача в БД с `SELECT FOR UPDATE SKIP LOCKED`), за да не се губят задачи при рестарт на Gunicorn и да се затварят коректно DB конекциите.
  - Свържете автоматичното замъгляване на лица/номера с публичното публикуване на снимки.

**Проверка за приемане (Етап 4).** Фонови задачи за `vision` се създават за `registry.RoadReport`, оцеляват при рестарт на уеб сървъра и не оставят висящи PostgreSQL конекции. **Етапът е реализиран и проверен.**

## Ред за реализация и критерии за приемане

| Етап | Основен резултат | Критерий за готовност |
| --- | --- | --- |
| 1. Функции в `registry` | Спам наказания, дубликати при подаване и „Преди/След“ в `registry` | Модерация и подаване работят изцяло с `registry` и отчитат спам/дубликати |
| 2. Засилен анти-спам | IP квоти, изискване за верифициран имейл и защита на login/register | Автоматични тестове блокират спам от един IP през множество акаунти |
| 3. Премахване на прототипа | Единна админ схема, чисти URL-и, без `/media/` в продукция и свити SQL права | Няма дублирани модели в `/admin/` и мъртви маршрути; `patch_app` има минимални права |
| 4. Модернизиране на `vision` | `VisionJob` върху `registry.RoadReport` и устойчив worker | Задачите се изпълняват извън уеб нишките и преминават нови тестове в `vision/tests.py` |
