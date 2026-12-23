# План за работни процеси, конкурентност и КСС оценки

**Приоритет:** P0 / P1 (критични бъгове в статусната машина и конкурентните транзакции).

Целта на този план е да отстрани логическите дефекти в жизнения цикъл на ремонтните задачи и инспекциите, да гарантира безопасна паралелна работа на PostgreSQL/S3 без deadlocks и HTTP `500` грешки, както и да подсигури математическата и типовата точност на КСС калкулаторите.

Този план надгражда [плана по v1.1](database-v1.1-roadmap.md) и [плана за каталога и КСС](catalog-estimates-and-contracts.md) и е тясно свързан с [плана за сигурност](security-hardening-and-media-safety.md).

## Текущо състояние (установено в кода)

1. **Грешен статус след приемане на оглед.** Когато инспектор приеме посещение за оглед без финално решение (`accept_visit=True, positive=None`), тригерът `patch_sync_inspection` ([0004_up.sql](../../registry/migrations/sql/0004_up.sql)) записва статус `inspection_accepted` и `completed_at`, а `RepairTask.STATUS_LABELS` и `RepairTask.stage` ([registry/models.py](../../registry/models.py)) го класифицират като `"Inspection passed"` и етап `"done"` („Завършени“), въпреки че сигналът още е `awaiting_inspection`.
2. **Пропуски в сроковете и инспекциите.** В `assignments.start()` ([repairs/assignments.py](../../repairs/assignments.py), [registry/workflow.py](../../registry/workflow.py)) изпълнителят може да удължи зададения от инспектора `deadline` до +365 дни без одобрение. В `decide_dates()` и `_task_dates.html` ([templates/repairs/_task_dates.html](../../templates/repairs/_task_dates.html)) не се изключват одобрените (`approved`) задачи, което води до HTTP `500`. `workflow.inspect()` презаписва бележките и инспектора от приемането на огледа при финална оценка, а при многопозиционна задача нов отчет по втора позиция презаписва `inspection_declined` от първата.
3. **Грешки при конкурентен достъп и заключвания.** `assignments.create()` ([repairs/assignments.py](../../repairs/assignments.py)) проверява несъществуващия в `psycopg2` атрибут `.sqlstate` вместо `.pgcode`, превръщайки всяко състезание при възлагане в HTTP `500`. Има AB-BA риск от deadlock между `workflow.inspect()` (`task_inspections` → `repair_tasks`) и останалите операции (`repair_tasks` → `task_inspections`), както и неподредено заключване в `release_items()` и `_link_unassigned_reports()`. В `proofs.submit()` ([repairs/proofs.py](../../repairs/proofs.py)) и `inspections.review()` ([repairs/inspections.py](../../repairs/inspections.py)) синхронното S3 качване се изпълнява вътре в `SELECT FOR UPDATE`, а при конфликт на версията (`409`/`400`) скритото поле `version` остава старо. `universal_estimate.py` ([reports/universal_estimate.py](../../reports/universal_estimate.py)) не улавя `ValueError` при паралелно потвърждаване.
4. **Бъгове в КСС и валидацията.** `universal_cost.py` ([registry/universal_cost.py](../../registry/universal_cost.py)) проверява `rate < MAX_TOTAL` *преди* `quantize("0.01")`, което позволява overflow в PostgreSQL (`max_digits=10`). `patch_cost.confirm()` ([registry/patch_cost.py](../../registry/patch_cost.py)) не записва `estimated_depth_cm`, приема празни редове `lines`, а `measured_estimate` ([reports/measured_estimate.py](../../reports/measured_estimate.py), [measured_estimate.html](../../templates/reports/measured_estimate.html)) не приема десетична запетая и пропуска `app_text`/`unit_text` филтрите. `estimates.confirm_finding()` ([registry/estimates.py](../../registry/estimates.py)) блокира второ откритие от същата снимка, ако основният сигнал вече е възложен. `location_accuracy` в [reports/forms.py](../../reports/forms.py) приема `Infinity` (води до `503`), а `import_prices.py` ([import_prices.py](../../registry/management/commands/import_prices.py)) приема булеви клетки като цени.

## Етап 1. Статусна машина и срокове на ремонтите

**Етапът е реализиран и проверен.**

- **Корекция на `inspection_accepted` ([registry/models.py](../../registry/models.py), [0004_up.sql](../../registry/migrations/sql/0004_up.sql)):**
  - Преместете `"inspection_accepted"` от етап `"done"` в етап `"check"` в `RepairTask.stage` и променете етикета му от `"Inspection passed"` на `"Visit accepted"` / `"Одобрен оглед"`.
  - Прегледайте тригера `patch_sync_inspection`, така че `completed_at` да се попълва едва при окончателно одобрение (`'approved'`), а не при междинно приемане на посещение.
- **Затваряне на пролуките в сроковете ([repairs/assignments.py](../../repairs/assignments.py), [registry/workflow.py](../../registry/workflow.py), [templates/repairs/_task_dates.html](../../templates/repairs/_task_dates.html)):**
  - Изключете `stage in {"closed", "done"}` от списъка „Заявки за срокове“, от шаблона `_task_dates.html` и от `workflow.decide_dates()` (и изчиствайте чакащите `requested_*` полета при окончателно одобрение).
  - В `DatesForm` и `workflow.start()` забранете на изпълнителя да задава `finish_to`, по-късен от `task.deadline`, когато задачата вече има възложен от инспектор срок (`deadline`), и проверявайте `finish_from <= finish_to` и валидността спрямо `contract.valid_until` в `AssignmentForm`.
  - Обработете граничните случаи: `workflow.revise()` да синхронизира или изчиства остарелите `finish_from`/`finish_to`; `workflow.reserve()` да не отхвърля легитимно резервиране за текущия ден около 23:59; добавете DB `CheckConstraint` за `finish_to >= finish_from` и `requested_to >= requested_from`; валидирайте входа на `cancel()` и `prioritize()` с ясни `ValueError`.
- **Запазване на данните от огледа ([registry/workflow.py](../../registry/workflow.py), [0004_up.sql](../../registry/migrations/sql/0004_up.sql)):**
  - В `workflow.inspect()` запазвайте бележките и инспектора от приемането на посещението отделно (или не ги презаписвайте, когато присъдата има празни бележки), и предотвратявайте повторно приемане на вече приет оглед с дублирани известия.
  - В `patch_sync_inspection` не връщайте статус на задачата към `'accepted'`, ако друга позиция от същата задача все още има отклонен оглед (`inspection_declined`).

**Проверка за приемане (Етап 1).** Приемането на оглед оставя задачата в „Чакащи проверка“ до прикачване на контролна снимка и положителна оценка; одобрена задача със стара заявка за срок не гърми с 500; изпълнител не може да удължи зададения от инспектор срок през `start`.

## Етап 2. Конкурентност, заключвания и коректна обработка на грешки

**Етапът е реализиран и проверен.**

- **Корекция на `psycopg2` обработката на грешки ([repairs/assignments.py](../../repairs/assignments.py)):**
  - В `create()` заменете `getattr(error.__cause__, "sqlstate", None)` с проверка за `getattr(error.__cause__, "pgcode", None) or getattr(getattr(error.__cause__, "diag", None), "sqlstate", None)`, за да се връща четима грешка във формата при конкурентни възлагания.
- **Предотвратяване на Deadlocks ([registry/workflow.py](../../registry/workflow.py), [0004_up.sql](../../registry/migrations/sql/0004_up.sql), [registry/geodata_import.py](../../registry/geodata_import.py)):**
  - Подредете заключванията в `workflow.inspect()` да заключват първо `RepairTask` (`select_for_update()`), преди да заключат `TaskInspection` и да задействат `patch_guard_inspection`.
  - В `patch_guard_inspection` заключвайте `repair_task_items FOR UPDATE` преди проверката на `e.active`.
  - В `workflow.release_items()` и `geodata_import._link_unassigned_reports()` сортирайте заключваните `road_reports` редове детерминистично по `pk` (`order_by("pk")` / `ORDER BY r.id`).
- **Изнасяне на S3 I/O извън DB заключванията и правилни 409 конфликти ([repairs/proofs.py](../../repairs/proofs.py), [repairs/inspections.py](../../repairs/inspections.py), [repairs/assignments.py](../../repairs/assignments.py)):**
  - Преместете `photos.save()` *извън* блока с `select_for_update()`, като при отказ/изключение в DB транзакцията изтривате качения S3 обект (компенсиращо `photos.delete()`).
  - Разделете уловените `DatabaseError`/`ValueError` конфликти от S3/мрежовите грешки (`BotoCoreError`/`ClientError`), за да връщате `409 Conflict` вместо подвеждащо `503`.
  - При `409` / конфликт на версията в `proofs.submit()` и `assignments.detail()` пререндирайте формата с актуалната `task.version` от базата, за да може потребителят да изпрати формата повторно без пълно презареждане.
- **Липсващи транзакции и входна валидация ([reports/universal_estimate.py](../../reports/universal_estimate.py), [repairs/contracts.py](../../repairs/contracts.py), [registry/catalog.py](../../registry/catalog.py), [reports/forms.py](../../reports/forms.py)):**
  - Уловете `ValueError` при `universal_cost.confirm()` в `reports/universal_estimate.py`, аналогично на `measured_estimate.py`.
  - Добавете заключване и обработка на грешки в `assignments.change_dates()` (вкл. забрана за презаписване на чакаща заявка или заявка без `finish_to`), `contracts.edit_contract()` (`select_for_update` + `ignore_conflicts=True`), `workflow._contract_for()` и `@transaction.atomic` в `catalog.sync_catalog()` / `sync_base_prices()`.
  - Ограничете `location_accuracy` в [reports/forms.py](../../reports/forms.py) с разумен `max_value` и проверка за `math.isfinite()`.

**Проверка за приемане (Етап 2).** Многонишкови `TransactionTestCase` тестове симулират паралелно възлагане, резервация, отчет и инспекция без HTTP `500` и без PostgreSQL deadlock; при конфликт на версията формата съдържа новата версия.

## Етап 3. КСС изчисления и точност на данните

**Етапът е реализиран и проверен.**

- **Защита от препълване и невалидни числа ([registry/universal_cost.py](../../registry/universal_cost.py), [registry/patch_cost.py](../../registry/patch_cost.py), [registry/models.py](../../registry/models.py)):**
  - В `calculate_quick()` и `calculate_boq()` проверявайте `0 <= rate < MAX_TOTAL` *след* `quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)` и отхвърляйте `NaN`/`Infinity`.
  - В `patch_cost.confirm()` и `universal_cost.confirm()` забранете потвърждаване на празен списък `lines` и проверявайте общата сума `< MAX_TOTAL`.
  - В `patch_cost.confirm()` записвайте и `estimated_depth_cm=inputs.get("thickness")` в `DamageDetection`, а в [registry/models.py](../../registry/models.py) добавете `CheckConstraint` за `estimated_length_m >= 0`.
- **Измервания, преводи и вторични открития ([reports/measured_estimate.py](../../reports/measured_estimate.py), [measured_estimate.html](../../templates/reports/measured_estimate.html), [registry/estimates.py](../../registry/estimates.py), [reports/views.py](../../reports/views.py)):**
  - Поддържайте десетична запетая (`"," -> "."`) в `PatchForm` ([reports/measured_estimate.py](../../reports/measured_estimate.py)) и добавете `{% load app_text %}` + `|app_text` / `|unit_text` в [measured_estimate.html](../../templates/reports/measured_estimate.html).
  - В `estimates.confirm_finding()` позволявайте потвърждаване на вторично откритие от същата снимка и когато основният сигнал вече е в статус `assigned_to_task` (или по-нататъшен активен статус); уеднаквете единицата `"л.м."` с `"м"`.
  - В `_unconfirmed_estimate()` ([reports/views.py](../../reports/views.py)) проверявайте непотвърдените оценки независимо дали `catalog_id` съвпада с първоначално избраната от гражданина категория.
  - В [import_prices.py](../../registry/management/commands/import_prices.py) отхвърляйте `bool` стойности (`isinstance(value, bool)`) и премахнете крехката точна проверка на текстовата формула.

**Проверка за приемане (Етап 3).** Стойности близо до `99999999.999` връщат валидационна грешка вместо PostgreSQL `DataError`; измерената дебелина при асфалтова кръпка се пази в `estimated_depth_cm`; въвеждането с десетична запетая и английският преглед на измереното КСС работят коректно; второ откритие от една снимка може да се потвърди след възлагане на първото.

## Ред за реализация и критерии за приемане

| Етап | Основен резултат | Критерий за готовност |
| --- | --- | --- |
| 1. Статусна машина и срокове | Коректен етап за `inspection_accepted`, валидни срокове, пазени бележки | Инспекторските и изпълнителските тестове покриват всички преходи без 500 |
| 2. Конкурентност и заключвания | `.pgcode` обработка, без deadlocks, S3 извън заключванията, чист 409 | Concurrency тестовете с паралелни заявки минават без deadlock/500 |
| 3. Точност на КСС | Без `Decimal` overflow, пълни данни в `DamageDetection`, запетая/преводи | Всички КСС изчисления и гранични стойности се валидират чисто |
