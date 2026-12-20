# Помощни скриптове (`scripts/`)

| Скрипт | Предназначение | Изисквания |
| --- | --- | --- |
| `check_s3_integration.py` | CI интеграционна проверка на живо S3 хранилище (`versitygw`) под ролята `patch_app` | Стартирано Compose обкръжение (`db`, `storage`) и заредени демо данни |
| `check_acceptance.py` / `acceptance_demo.py` | Пълен сценарий за приемане и възстановяване от архив в изолирани Compose проекти | Docker Compose |
| `build_ruse_zones.py` | Офлайн генериране на `docs/reference/ruse-zones.geojson` от чернови и улични сегменти (инициализира Django само в `build_zones()`) | PostGIS БД |
| `extract_ruse_streets.py` | Офлайн извличане на границите и улиците на Русе от Geofabrik Bulgaria PBF | Отделна инсталация: `pip install "osmium>=4"` (не е в `requirements.txt`) |
| `check_ruse_pilot_addresses.sql` | Историческа офлайн SQL проверка за временните pilot таблици (`street_import`, `street_segment`) | `psql` (не се използва от работещия сайт) |
