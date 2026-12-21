# План за сигурност, обработка на снимки и контрол на достъпа

**Приоритет:** P0 — най-висок (преди продукционно натоварване и публична употреба).

Целта на този план е да затвори установените пробиви в сигурността при обработката и сервирането на снимки, да уеднакви проверките за роли и права в HTTP и SQL слоя, да защити фирмите и договорите от неоторизирани промени и да добави базови механизми за акаунти като „Забравена парола“ и споделен кеш между процесите.

Този план е независим от оптимирането на топлинната карта и пенсионирането на прототипа, като задава основата за сигурна работа на системата.

## Текущо състояние (установено в кода)

1. **Stored XSS и EXIF теч при снимки.** `save()` в [registry/photos.py](../../registry/photos.py) записва `ContentType=upload.content_type` директно от клиентската заявка в S3, а `private_photo_response()` в [reports/views.py](../../reports/views.py) го сервира без allowlist (риск от XSS с `text/html` при `SECURE_CONTENT_TYPE_NOSNIFF=True`). Освен това оригиналните снимки не се прекодират с цел чистене на EXIF/GPS метаданни и се показват публично без анонимизиране чрез `public_photo()` ([damages/views.py](../../damages/views.py)) и резервния клон в `before_after()` ([reports/views.py](../../reports/views.py)).
2. **Липсващ лимит за размер и риск от Decompression Bomb (DoS).** Нито [reports/forms.py](../../reports/forms.py), нито `validate_photo()` / `measure()` в [reports/photo_quality.py](../../reports/photo_quality.py) ограничават размера на файла или размерите на изображението преди `image.load()` и пълнокадрово `convert("L")`. Всички Pillow формати (вкл. без MIME в `Image.MIME`) се приемат и могат да предизвикат грешка `503` в `boto3`.
3. **HTTP, Auth и продукционни пробиви.** `toggle_block()` ([accounts/views.py](../../accounts/views.py)) приема `GET` заявки; `csrf_failure()` ([PATCH/errors.py](../../PATCH/errors.py)) предава директно `HTTP_REFERER` към `retry_url` в [error.html](../../templates/error.html); `reports:demo_analysis` ([reports/urls.py](../../reports/urls.py), [reports/views.py](../../reports/views.py)) не проверява `settings.DEBUG` в сървърния код; `task_detail()` ([repairs/views.py](../../repairs/views.py)) позволява достъп на граждани до прототипни задачи; `override_priority()` ([damages/views.py](../../damages/views.py)) приема `GET` и невалидирани числа; проверките за `is_superuser` се разминават с `role` в отделни view-та и в SQL функцията `patch_delete_zone` ([0013_close_and_purge_zones.py](../../registry/migrations/0013_close_and_purge_zones.py)); липсва `SECURE_HSTS_SECONDS` в [PATCH/settings.py](../../PATCH/settings.py).
4. **Пробиви при фирми и договори.** `Contractor.is_active` не се проверява в активните операции по задачи, доказателства и снимки ([registry/workflow.py](../../registry/workflow.py), [repairs/assignments.py](../../repairs/assignments.py), [repairs/proofs.py](../../repairs/proofs.py)) и в тригера `patch_guard_inspection` ([0004_up.sql](../../registry/migrations/sql/0004_up.sql)). `Contract.contractor` може да се сменя през [repairs/contracts.py](../../repairs/contracts.py) и [registry/admin.py](../../registry/admin.py), с което се прехвърлят чужди задачи и снимки. `_contract_for()` в [registry/workflow.py](../../registry/workflow.py) тихомълком реактивира спрени от администратор `PATCH-OPEN-*` договори. В [accounts/forms.py](../../accounts/forms.py) всеки представител на фирма може да сменя споделеното `Contractor.company_name`.
5. **Липсващи функции за акаунти и кеш.** Липсва поток за възстановяване на забравена парола в [accounts/urls.py](../../accounts/urls.py) и [login.html](../../templates/accounts/login.html). В [PATCH/settings.py](../../PATCH/settings.py) няма споделен `CACHES` backend, поради което cooldown кешът за имейл верификация ([accounts/verification.py](../../accounts/verification.py)) не се споделя между Gunicorn worker-ите.

## Етап 1. Безопасна обработка и сервиране на снимки

**Етапът е реализиран и проверен.**

- **Сървърно прекодиране и чистене на EXIF ([registry/photos.py](../../registry/photos.py), [reports/photo_quality.py](../../reports/photo_quality.py)):**
  - При качване на снимка (оригинал, доказателство за ремонт, контролна снимка) прекодирайте изображението с Pillow (`ImageOps.exif_transpose`, конвертиране към `RGB` и запис като каноничен JPEG или WebP), за да се премахнат напълно EXIF/GPS/камера метаданните и да се елиминира клиентският `Content-Type`.
  - Подавайте към `put_object` изрично сървърно определения `ContentType` (`image/jpeg` или `image/webp`), вместо `upload.content_type`.
- **Защита от големи файлове и Decompression Bomb ([reports/photo_quality.py](../../reports/photo_quality.py), [reports/forms.py](../../reports/forms.py)):**
  - Наложете максимален размер на качвания файл (напр. 10 MB) в началото на валидацията на формата и в [PATCH/settings.py](../../PATCH/settings.py).
  - Проверявайте `image.format in {"JPEG", "PNG", "WEBP"}` и размерите (`image.size`, напр. до 4096×4096 px) и задайте по-нисък `Image.MAX_IMAGE_PIXELS` *преди* `image.load()`. В `measure()` използвайте `image.draft("L", ...)` или `thumbnail()` преди `convert("L")`.
  - Улавяйте изрично `PIL.Image.DecompressionBombError` като грешка за валидация (`400`), а не `500`/`503`.
- **Втвърдяване на `private_photo_response` и публичните снимки ([reports/views.py](../../reports/views.py), [damages/views.py](../../damages/views.py), [registry/models.py](../../registry/models.py)):**
  - В `private_photo_response` допускайте само строг allowlist от image MIME типове и добавете хедъри `X-Content-Type-Options: nosniff`, `Content-Disposition: inline` и `Content-Security-Policy: default-src 'none'`.
  - Премахнете публичния fallback към неанонимизиран `original_image` в `before_after()` и прегледайте правилата за публично показване в `public_photo()` (анонимизация или достъп според статуса на CV/анонимизацията).
  - Добавете `CheckConstraint` в [registry/models.py](../../registry/models.py) за `RoadReport.annotated_image_url` (`^https://[^/\s]+`), съответстващ на останалите URL полета за снимки.

**Проверка за приемане (Етап 1).** Качването на JPEG/PNG с EXIF GPS данни записва в S3 чист файл без EXIF; опит за качване на фалшив `Content-Type: text/html`, невалиден формат (BMP/TIFF) или огромна по пиксели снимка се отхвърля с ясна грешка при валидация; отговорът на `private_photo_response` винаги връща image MIME тип и `Content-Security-Policy: default-src 'none'`.

## Етап 2. Затваряне на HTTP, Auth и продукционни пробиви

**Етапът е реализиран и проверен.**

- **Защита на администраторски и модерационни действия:**
  - Добавете `@require_POST` (или явна проверка `request.method == "POST"`) в `toggle_block()` ([accounts/views.py](../../accounts/views.py)). В `review_role_request()` валидирайте `decision in {"approve", "decline"}` и поддържайте консистентност на полето `contractor` при смяна на роля.
  - В `override_priority()` ([damages/views.py](../../damages/views.py)) добавете `@require_POST`, `try/except ValueError` и проверка за диапазон `1 <= value <= 4` (HTTP `400` при невалидни данни).
- **Валидиране на `retry_url` и ограничаване на демо/стари екрани:**
  - В `csrf_failure()` ([PATCH/errors.py](../../PATCH/errors.py)) проверявайте `HTTP_REFERER` чрез `url_has_allowed_host_and_scheme(..., allowed_hosts={request.get_host()}, require_https=request.is_secure())`, преди да подадете `retry_url` към [error.html](../../templates/error.html).
  - Ограничете `reports:demo_analysis` ([reports/urls.py](../../reports/urls.py), [reports/views.py](../../reports/views.py)) с проверка `if not settings.DEBUG: raise Http404`.
  - В `task_detail()` ([repairs/views.py](../../repairs/views.py)) добавете `@role_required(UserRole.MUNICIPAL_OFFICIAL, UserRole.ADMIN, UserRole.CONTRACTOR)`, за да нямат гражданите достъп до `/repairs/<uuid>/`.
- **Единни проверки за `is_superuser` и HSTS:**
  - Уеднаквете проверките за достъп в [reports/views.py](../../reports/views.py), [damages/views.py](../../damages/views.py), [damages/zones.py](../../damages/zones.py), [repairs/assignments.py](../../repairs/assignments.py) и [repairs/proofs.py](../../repairs/proofs.py), така че `is_superuser` да съответства на `@role_required` и `user.can_moderate`, както и в SQL функцията `patch_delete_zone` ([0013_close_and_purge_zones.py](../../registry/migrations/0013_close_and_purge_zones.py)).
  - В [PATCH/settings.py](../../PATCH/settings.py) (при `not DEBUG`) конфигурирайте `SECURE_HSTS_SECONDS`, `SECURE_HSTS_INCLUDE_SUBDOMAINS` и `SECURE_HSTS_PRELOAD`.

**Проверка за приемане (Етап 2).** `GET` към `toggle_block` или `override_priority` връща `405`; `POST` към `/reports/registry/<uuid>/demo-analysis/` при `DEBUG=False` връща `404`; външен `Referer` при CSRF грешка не се показва като `retry_url`; гражданин получава `403` на `repairs:detail`; `python manage.py check --deploy` не докладва липсващ HSTS.

## Етап 3. Защита на фирмите и договорите

**Етапът е реализиран и проверен.**

- **Блокиране на деактивирани фирми (`Contractor.is_active=False`):**
  - Проверявайте `actor.contractor.is_active` и `task.contract.is_active` (или съответно деактивираната фирма да губи достъп до текущи операции) в `visible_tasks()`, `own_task()`, `start()`, `release()`, `change_dates()` ([repairs/assignments.py](../../repairs/assignments.py)), `submit()` и `photo()` ([repairs/proofs.py](../../repairs/proofs.py)), както и в `_own_task()`, `respond()` и `submit_proof()` ([registry/workflow.py](../../registry/workflow.py)).
  - Добавете същата проверка за `contractors.is_active` в PostgreSQL тригера `patch_guard_inspection` ([0004_up.sql](../../registry/migrations/sql/0004_up.sql)).
- **Неизменяемост на фирмата по договор и контрол върху `_contract_for()`:**
  - Забранете промяната на `Contract.contractor` след създаване на договора (или при наличие на задачи) във формата `ContractForm` ([repairs/contracts.py](../../repairs/contracts.py)), в `ContractAdmin` ([registry/admin.py](../../registry/admin.py)) и чрез тригер в базата данни.
  - В `_contract_for()` ([registry/workflow.py](../../registry/workflow.py)) търсете по `contractor=contractor` заедно с `contract_number`, и не реактивирайте автоматично договори, които администратор умишлено е отбелязал като `is_active=False` или с изтекъл срок (или изисквайте изричен активен договор за саморезервиране).
- **Защита на фирменото име:**
  - Ограничете редакцията на споделеното `Contractor.company_name` в `ContractorProfileForm` ([accounts/forms.py](../../accounts/forms.py)), за да не може отделен представител без админ права да преименува фирма за всички останали нейни потребители и договори.

**Проверка за приемане (Етап 3).** Деактивирана фирма не може да отваря задачи, да сваля частни снимки или да подава доказателства; при редакция на съществуващ договор полето за фирма не може да се сменя; спрян от администратор `PATCH-OPEN-*` договор не се реактивира сам при опит за резервация.

## Етап 4. „Забравена парола“ и централизиран кеш (`CACHES`)

**Етапът е реализиран и проверен.**

- **Възстановяване на забравена парола:**
  - Добавете стандартния поток за смяна/възстановяване на забравена парола (`PasswordResetView`, `PasswordResetDoneView`, `PasswordResetConfirmView`, `PasswordResetCompleteView`) в [accounts/urls.py](../../accounts/urls.py) със стилизирани шаблони и преводи на BG/EN.
  - Добавете линк „Забравена парола?“ във формата за вход ([login.html](../../templates/accounts/login.html)).
- **Споделен `CACHES` backend:**
  - Конфигурирайте в [PATCH/settings.py](../../PATCH/settings.py) споделен кеш (напр. Redis при наличен `REDIS_URL` или PostgreSQL `DatabaseCache` без външни услуги), вместо локалния `LocMemCache`.
  - Проверете, че cooldown-ът за повторно изпращане на верификационен имейл ([accounts/verification.py](../../accounts/verification.py)) и бъдещите rate-limit броячи работят консистентно между множество Gunicorn worker-и.

**Проверка за приемане (Етап 4).** Потребител може да заяви нулиране на парола от страницата за вход и да завърши смяната чрез генерирания линк; повторното изпращане на имейл за верификация се блокира за 2 минути независимо кой worker обслужва заявката.

## Ред за реализация и критерии за приемане

| Етап | Основен резултат | Критерий за готовност |
| --- | --- | --- |
| 1. Безопасна обработка на снимки | EXIF чистене, re-encode, защита от bomb DoS, строг MIME/CSP | Тестове за размера, форматите, EXIF и XSS хедърите минават успешно |
| 2. HTTP, Auth и продукционни защити | `POST` мутации, валиден `retry_url`, `DEBUG`-gate на демото, HSTS | Невалидни `GET`/достъп до демо/граждански достъп се отказват с 405/404/403 |
| 3. Защита на фирми и договори | Забрана за неактивни фирми, неизменяем `Contract.contractor`, чист `_contract_for` | Интеграционни и тригер тестове потвърждават изолацията между фирми |
| 4. Забравена парола и споделен кеш | Работещ Password Reset поток и споделен `CACHES` backend | Потребител сменя забравена парола; кешът се споделя между процеси |
