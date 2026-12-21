# План за DevOps, Railway внедряване и тестово покритие

**Приоритет:** P1 / P2 (сигурност на deploy-а, CI под реалната роля в БД и попълване на тестовите празнини).

Целта на този план е да направи внедряването на Railway по-бързо, надеждно и подходящо за хоризонтално скалиране, да приведе GitHub Actions CI по-близо до реалната продукционна среда (`patch_app` и S3 хранилище) и да запълни празните тестови файлове и QA скриптовете.

Този план надгражда инструкциите в [Пускане в Railway](../deployment/railway.md) и [QA ръководството](../../qa/README.md).

## Текущо състояние (установено в кода)

1. **Тежък `startCommand` в Railway и разминаване с `Procfile`.** В [railway.json](../../railway.json) всяко стартиране на контейнера изпълнява последователно `migrate`, `collectstatic`, `seed_patch`, `import_prices`, `import_ruse_geodata --deactivate-demo` и `ensure_superuser` преди `gunicorn`. Това забавя старта близо до 120s healthcheck timeout, създава риск от колизии при повече от 1 реплика и се разминава с [Procfile](../../Procfile), където липсват `import_prices` и `import_ruse_geodata`.
2. **CI тества като PostgreSQL superuser `postgres`, не като `patch_app`.** В [.github/workflows/pull-request.yml](../../.github/workflows/pull-request.yml) тестовете се изпълняват през услугата `migrate` ([compose.yaml](../../compose.yaml)), която използва `DB_USER: postgres`. Продукционното уеб приложение работи като `patch_app` с ограничени SQL права — пропуснати `GRANT` права минават CI и гърмят с PostgreSQL `42501 permission denied` в продукция.
3. **Липсващи проверки в CI.** Pipeline-ът се пуска само при `pull_request` към `main` (не и при `push`, без `concurrency` група), не пуска линтер (`ruff`), `manage.py check --deploy`, `pip-audit`, нито интеграционен тест с `versitygw` (`storage` в Compose).
4. **Празни тестови файлове и QA/repo хигиена.** [damages/tests.py](../../damages/tests.py), [repairs/tests.py](../../repairs/tests.py) и [vision/tests.py](../../vision/tests.py) са празни. Липсват многонишкови `TransactionTestCase` тестове за конкурентност. [smoke_submit.py](../../qa/automated/smoke_submit.py) има хардкоднат локален URL/пароли/улица и не тества `repairs`; [build_ruse_zones.py](../../scripts/build_ruse_zones.py) вика `django.setup()` при import; [extract_ruse_streets.py](../../scripts/extract_ruse_streets.py) изисква `osmium`, който не е в [requirements.txt](../../requirements.txt); в git са комитнати локални IDE настройки (`.idea/`, `.claude/`).

## Етап 1. Оптимизация на Railway внедряването

- **Разделяне на `preDeployCommand` и `startCommand` ([railway.json](../../railway.json), [Procfile](../../Procfile)):**
  - Преместете `migrate --noinput`, `seed_patch --catalog-only`, `import_prices`, `import_ruse_geodata --deactivate-demo` и `ensure_superuser` в `preDeployCommand` на `railway.json` (изпълнява се веднъж на deploy, а не при всяко стартиране/скалиране на контейнер).
  - Оставете `collectstatic --noinput` единствено в build стъпката ([Dockerfile](../../Dockerfile)) и сведете `startCommand` само до стартиране на `gunicorn`.
  - Синхронизирайте или пенсионирайте `Procfile`, така че да няма два противоречиви стартови скрипта; актуализирайте [Пускане в Railway](../deployment/railway.md).

**Проверка за приемане (Етап 1).** Деплой в тестова Railway среда изпълнява миграциите и seed командите веднъж в pre-deploy фазата; контейнерът с `gunicorn` стартира и отговаря на `/` healthcheck за секунди.

## Етап 2. По-строг CI в GitHub Actions

**Етапът е реализиран и проверен.**

- **Тестване под реалната роля `patch_app` ([.github/workflows/pull-request.yml](../../.github/workflows/pull-request.yml)):**
  - Прилагайте миграциите като `postgres`, след което пускайте `python manage.py test --noinput` с `DB_USER=patch_app` и `DB_PASSWORD` (съобразено със създаването на тестовата БД или правата в `db/20-access.sh`), за да се хващат липсващи SQL привилегии още в PR-а.
- **Тригери, качество и сигурност в CI:**
  - Добавете `push` към `main`, `workflow_dispatch` и `concurrency` група за автоматично спиране на остарели runs.
  - Добавете стъпки за `ruff` (линтър/форматиране), `python manage.py check --deploy` (с необходимите prod env променливи) и `pip-audit` за уязвими зависимости.
- **Интеграционна проверка с S3 (`versitygw`):**
  - Добавете отделен или периодичен job, който стартира `storage` (`versitygw`) и изпълнява реална проверка на качване/четене/триене на снимки (или `scripts/check_acceptance.py`), вместо всички S3 тестове в CI да са с mock.

**Проверка за приемане (Етап 2).** Всяко PR и push към `main` минава `ruff`, `check --deploy`, `pip-audit`, `makemigrations --check --dry-run` и тестове под `patch_app`, както и S3 проверка.

## Етап 3. Попълване на тестовите празнини и QA/repo хигиена

**Етапът е реализиран и проверен.**

- **Тестове за празните приложения ([damages/tests.py](../../damages/tests.py), [repairs/tests.py](../../repairs/tests.py), [vision/tests.py](../../vision/tests.py)):**
  - В `damages/tests.py`: тестове за `save_zone` (припокриване, изпадащи сигнали, неактивни зони), `delete_zone` (S3 почистване, многопозиционни задачи), `catalog` ценови промени, `heatmap_streets`, `patch_heat_cells` и статистики `zones`/`zone`.
  - В `repairs/tests.py`: тестове за `assignments.release`, `decide_dates` (отказ и забрана върху `approved`), `change_dates` IDOR/презаписване, `edit_contract`, забрана за неактивна фирма и `inspections.review` (запазване на бележки/етап).
  - В `vision/tests.py`: тестове за `VisionJob`, неуспешна обработка и privacy blur.
- **Тестове за конкурентност:**
  - Добавете `TransactionTestCase` тестове с нишки (`threading`) за паралелно резервиране, възлагане (`psycopg2` `.pgcode`), потвърждаване на КСС и инспекции.
- **QA скриптове, помощни скриптове и `.gitignore`:**
  - Параметризирайте [smoke_submit.py](../../qa/automated/smoke_submit.py) чрез environment променливи (`PATCH_BASE_URL`, тестови акаунти), използвайте `urllib.parse.urlencode` при вход, добавете почистване или изолиран режим и включете проверка на `repairs` потока.
  - Преместете `django.setup()` в `main()` на [build_ruse_zones.py](../../scripts/build_ruse_zones.py); документирайте изискването за `osmium` в `scripts/README` / коментар за [extract_ruse_streets.py](../../scripts/extract_ruse_streets.py) и изчистете или документирайте остарелия [check_ruse_pilot_addresses.sql](../../scripts/check_ruse_pilot_addresses.sql).
  - Добавете `.idea/` и `.claude/` в [.gitignore](../../.gitignore) и ги премахнете от git индекса (`git rm -r --cached`) при подходящ PR.

**Проверка за приемане (Етап 3).** Няма празни `tests.py` файлове; многонишковите тестове за конкурентност минават стабилно; `smoke_submit.py` работи срещу произволен тестови URL чрез env променливи.

## Ред за реализация и критерии за приемане

| Етап | Основен резултат | Критерий за готовност |
| --- | --- | --- |
| 1. Railway deploy | `preDeployCommand` за миграции/seed, бърз `startCommand` | Единствена конфигурация с `Procfile` и бърз healthcheck |
| 2. По-строг CI | Тестове с `patch_app`, `ruff`, `check --deploy`, `pip-audit`, `versitygw` | CI улавя липсващи SQL права, стил и уязвимости преди merge |
| 3. Тестове и QA хигиена | Покрити `damages`, `repairs`, `vision`, concurrency тестове и чист repo | Всички нови тестове минават и няма локални IDE папки в git |
