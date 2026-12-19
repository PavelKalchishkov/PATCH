# План за производителност, топлинна карта, S3 и база данни

**Приоритет:** P0 за топлинната карта (риск от претоварване на PostgreSQL) / P1 за S3, индекси и заявки.

Целта на този план е да премахне тесните места в производителността на публичните карти, списъците със снимки и справките, така че системата да издържа на реален градски трафик и голям брой сигнали без висока CPU/RAM консумация в PostgreSQL и Gunicorn.

Този план надгражда визуализацията от [плана по v1.1](database-v1.1-roadmap.md) и [плана за геоданните на Русе](ruse-geodata.md).

## Текущо състояние (установено в кода)

1. **Тежък некеширан PostGIS overlay в `heatmap_streets` (DoS вектор).** Публичният ендпойнт `GET /damages/map/heat/streets.geojson` в [damages/statistics.py](../../damages/statistics.py) е декориран с `@never_cache`. На всяка заявка изпраща ~1.5 MB JSON (3 951 OSM улични отсечки от [ruse-streets.json.gz](../reference/ruse-streets.json.gz)) като SQL параметър, парсва геометриите, изчислява `ST_Union` на активните зони, изпълнява `ST_Intersection`, `ST_Difference` и `ST_Dump` върху всички 3 951 улици и неиндексиран `LATERAL ST_DWithin`, след което препарсва и сериализира целия GeoJSON. На клиентите [heatmap.js](../../static/js/heatmap.js) също обработва и пребоядисва хиляди линии наведнъж.
2. **Риск от срив в `patch_heat_cells`.** Изгледът `patch_heat_cells` ([0010_stage_seven_statistics.py](../../registry/migrations/0010_stage_seven_statistics.py)) преобразува директно с `ST_Transform(m.geom, 32635)` и каства към `integer`. След миграция [0015_reports_outside_zones.py](../../registry/migrations/0015_reports_outside_zones.py) сигнали с координати извън UTM 35N могат да предизвикат PROJ грешка или `integer` overflow.
3. **S3 клиент и пълноразмерни снимки като миниатюри.** `client()` в [registry/photos.py](../../registry/photos.py) чете `PATCH_S3_SECRET_FILE` от диска и създава нов `boto3.client("s3")` при всяка заявка (без HTTP/TLS connection pooling). Списъците (`moderate.html`, `list.html`, `stat_zone.html`, `stat_street.html`) зареждат многомегабайтови оригинали с `@never_cache` ([damages/views.py](../../damages/views.py), [reports/views.py](../../reports/views.py)) през Django WSGI.
4. **Липсващи индекси, N+1 заявки и непагинирани списъци.** Липсват индекси по `(status, -created_at)` в `RoadReport`, `(type, related_task_id)` и `(recipient_user, -created_at)` в `Notification`, `(status, deadline)` и `UNIQUE(serial)` в `RepairTask`, съставен индекс в `Contract` и частичен GiST индекс `WHERE is_active` в `Street` ([registry/models.py](../../registry/models.py), [0004_up.sql](../../registry/migrations/sql/0004_up.sql)). `RepairTask.name`, `registry/admin.py` ([registry/admin.py](../../registry/admin.py)), `home` ([PATCH/views.py](../../PATCH/views.py)), `statistics.zone`, `context_processors.py` ([accounts/context_processors.py](../../accounts/context_processors.py)) и `moderate.html` правят множество излишни или N+1 заявки. `map_geojson`, `public_register`, `moderation_queue` и `user_directory` нямат пагинация/ограничение.
5. **Пикове в паметта и N+1 записи при геоимпорт.** [registry/geodata_import.py](../../registry/geodata_import.py) подава всички пътни сегменти като един гигантски `%s::jsonb` параметър, зарежда целия файл неколкократно в RAM и извиква `.save()` поединично за всяка зона и улица, дори когато няма промяна (`changed == False`).

## Етап 1. Оптимизация на топлинната карта и PostGIS изгледите

**Етапът е реализиран и проверен.**

- **Материализиране на извънзоновите улични отсечки ([damages/statistics.py](../../damages/statistics.py), [registry/geodata_import.py](../../registry/geodata_import.py), [damages/zones.py](../../damages/zones.py)):**
  - Създайте постоянна таблица (или материализиран слой) в PostGIS с GiST индекс за изрязаните извънзонови OSM отсечки (`outside_streets`), която се преизчислява само при промяна на зона (`save_zone` / `delete_zone`) или при `import_ruse_geodata`, вместо на всяка HTTP заявка.
  - Променете съпоставянето на сигнали извън зони (`outside_candidates`), така че при кръстовище да се избира най-близката отсечка (`ORDER BY ST_Distance(...) LIMIT 1`), вместо да отпада в `unmatched_report` заради `HAVING count(*) = 1`.
- **Кеширане и олекотяване на GeoJSON отговорите ([damages/statistics.py](../../damages/statistics.py), [damages/zones.py](../../damages/zones.py)):**
  - Добавете сървърно и HTTP кеширане (`ETag` / `Cache-Control` + кеш ключ с версия, инвалидиран при промяна на сигнал, оценка или зона) за `heatmap_streets` и `zones_geojson`.
  - При нужда опростявайте геометриите с `ST_SimplifyPreserveTopology` до подходяща резолюция за картата.
- **Защита на `patch_heat_cells` ([0010_stage_seven_statistics.py](../../registry/migrations/0010_stage_seven_statistics.py)):**
  - Добавете граничен филтър (напр. валиден обхват около България/UTM 35N) преди `ST_Transform(m.geom, 32635)`, така че сигнали извън региона да не чупят изгледа с PROJ/integer грешки.

**Проверка за приемане (Етап 1).** `EXPLAIN ANALYZE` върху заявката за топлинната карта не парсва JSONB отсечки на живо и използва пространствени индекси; повторно зареждане връща `304 Not Modified` или кеширан резултат; сигнал с координати извън UTM 35N не срива `patch_heat_cells`.

## Етап 2. S3 пул, миниатюри и HTTP кеширане

**Етапът е реализиран и проверен.**

- **Споделен S3 клиент ([registry/photos.py](../../registry/photos.py)):**
  - Използвайте кеширан singleton (напр. с `@lru_cache` или thread-safe инициализация при променена конфигурация) за `boto3.client("s3")`, за да се преизползват SSL контекстът, urllib3 пулът и тайната от `PATCH_S3_SECRET_FILE`.
- **Генериране на миниатюри и кеш хедъри ([registry/photos.py](../../registry/photos.py), [damages/views.py](../../damages/views.py), [reports/views.py](../../reports/views.py)):**
  - При запис на снимка генерирайте олекотена миниатюра (напр. до 400 px ширина, JPEG), която да се използва в таблиците и картичките (`stat_zone.html`, `stat_street.html`, `list.html`, `moderate.html`), а пълният размер да се отваря при преглед на детайл.
  - Заменете `@never_cache` върху неизменяемите снимки по UUID/ключ с подходящ `Cache-Control` и `ETag` (`public, max-age=86400` за публични снимки в `damages:public_photo` и `private, max-age=300` за частните снимки в `private_photo_response`).

**Проверка за приемане (Етап 2).** Страницата със статистика на зона с 50 улици зарежда олекотени миниатюри с HTTP кеширане; `photos.py` не отваря `PATCH_S3_SECRET_FILE` и не създава нов `boto3` клиент при всяка картинка.

## Етап 3. База данни, индекси, N+1 заявки, пагинация и `geodata_import`

**Етапът е реализиран и проверен.**

- **Нови индекси в PostgreSQL ([registry/models.py](../../registry/models.py), [0004_up.sql](../../registry/migrations/sql/0004_up.sql)):**
  - Добавете индекси: `RoadReport(status, -created_at)`, `Notification(type, related_task_id)` и `Notification(recipient_user, -created_at)`, `RepairTask(status, deadline)` и `UNIQUE` ограничение върху `RepairTask.serial`, `Contract(contractor_id, is_active, valid_from, valid_until)` и частичен GiST индекс `WHERE is_active` върху `Street.line_geom`.
- **Премахване на N+1 заявки и многократни сканирания:**
  - Осигурете предварително зареждане (`select_related`/`prefetch_related`) за `RepairTask.name` ([registry/models.py](../../registry/models.py)) и добавете `list_select_related` в [registry/admin.py](../../registry/admin.py).
  - Обединете 4-те отделни заявки в `home()` ([PATCH/views.py](../../PATCH/views.py)) и 4-те сканирания на `patch_public_map` в `statistics.zone()` ([damages/statistics.py](../../damages/statistics.py)) с условна агрегация (`Count(..., filter=...)`).
  - Оптимизирайте корелираната подзаявка в `patch_report_progress` и намалете броя `COUNT(*)` заявки на всяко презареждане в [accounts/context_processors.py](../../accounts/context_processors.py) (вкл. премахване на броенето от старата прототипна таблица след пенсионирането ѝ).
- **Пагинация и `geodata_import.py`:**
  - Добавете пагинация в `public_register`, `moderation_queue` и `user_directory`, както и viewport/bbox филтриране или ограничение в `map_geojson` ([damages/views.py](../../damages/views.py)).
  - В [registry/geodata_import.py](../../registry/geodata_import.py): обработвайте пътните сегменти на партиди (batches) вместо един голям JSONB параметър, пропускайте `.save()` за непроменени зони/улици чрез `bulk_create`/`bulk_update`, и отстранете бъговете при дублиран `code`, размяна на имена (`IntegrityError`) и резервното четене на `osm_timestamp` / `source_sha256`.

**Проверка за приемане (Етап 3).** `makemigrations --check --dry-run` минава чисто; заявките за `home`, `zone` и `/admin/` падат до фиксиран брой SQL заявки независимо от броя редове; `import_ruse_geodata` при повторно пускане не презаписва непроменени редове; списъците са пагинирани.

## Ред за реализация и критерии за приемане

| Етап | Основен резултат | Критерий за готовност |
| --- | --- | --- |
| 1. Топлинна карта и PostGIS | Материализирани извънзонови улици, кеширан GeoJSON, безопасен `patch_heat_cells` | `heatmap_streets` не прави 3 951 overlay операции на заявка; тестове за извън-UTM точки |
| 2. S3 пул и миниатюри | Singleton S3 клиент, 400px миниатюри, `Cache-Control`/`ETag` | Списъците зареждат миниатюри с кеш хедъри вместо пълни оригинали |
| 3. Индекси, N+1, пагинация и геоимпорт | Нови DB индекси, условни агрегации, пагинация и batch геоимпорт | Намален брой SQL заявки под товар; повторен геоимпорт без излишни `UPDATE`-и |
