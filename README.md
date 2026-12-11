# PATCH — Road Inspector & Registry

A web app for reporting road damage. Citizens photograph damage, inspectors verify it,
contractors repair it, and everyone can follow progress on a map. The interface is in
Bulgarian by default, with an English switch (`BG | EN`).

Built with Django 6.1, Python 3.12 and PostgreSQL with PostGIS.

See the [project documentation](docs/README.md) for the system overview, data model,
development plan, and deployment guide. The [QA guide](qa/README.md) shows where to
contribute test cases and record release results.

## Local demo with PostGIS and private photo storage

Start Docker Desktop (Linux containers). Put two different random passwords in a local
`.env` file as `PATCH_OWNER_PASSWORD` and `PATCH_APP_PASSWORD`. Compose keeps the
database in its own volume. The site listens on localhost port 8000, or `PATCH_WEB_PORT`.

```sh
docker compose up --build -d web
docker compose run --rm migrate python manage.py seed_patch
docker compose run --rm migrate python manage.py seed_geography
docker compose run --rm migrate python manage.py import_prices
```

If you registered your own Ruse zones and the heat map has missing street lines, load
named and unnamed streets and service roads using the current zone boundaries. Add `--link-missing-reports`
to associate existing reports with the only active street within 30 metres in their zone:

```sh
docker compose run --rm migrate python manage.py import_ruse_geodata --streets-only --link-missing-reports
```

Open <http://localhost:8000/>. To exercise stage 2, sign in as the demo citizen, select a damage type and take a photo. The demo covers two synthetic zones near Ruse. For a desktop walkthrough, set the browser's geolocation override before taking the photo.

| Latitude | Longitude | Expected location |
| --- | --- | --- |
| 43.840000 | 25.950000 | Western zone, Демонстрационна street |
| 43.840000 | 25.970000 | Eastern zone, a different street also named Демонстрационна |
| 43.840000 | 25.960000 | Shared boundary, select either zone |
| 43.845000 | 25.950000 | Western zone only, no street within 30 m |

Open **My reports**, then sign in as the inspector, open **Review** and verify the report. The public map now shows its location. Only the author and municipal reviewers can open the original photo. For an automated HTTP walkthrough against a disposable running demo on port 8000, run `python qa/automated/smoke_submit.py` with Pillow installed. Each run creates and verifies one signal.

Compose initializes a private VersityGW S3 bucket over HTTPS. Docker volumes hold the objects, a local certificate and a generated storage password. The storage service has no published host port. Outside Compose, configure `PATCH_S3_ENDPOINT` (HTTPS origin), `PATCH_S3_BUCKET`, `PATCH_S3_REGION`, `PATCH_S3_KEY` and `PATCH_S3_SECRET` (or `PATCH_S3_SECRET_FILE`), and optionally `PATCH_S3_CA` for a private CA. Provision a private bucket with read, write and delete access for the application.

Sign in with each demo account in the table below,
visit the profile, then open `/accounts/users/`. Only the administrator should see
the user directory. Register a new citizen, open the email verification link on the
local profile, sign out, and sign in again. Stop the local stack with `docker compose stop`.

```sh
docker compose run --rm migrate python manage.py makemigrations --check --dry-run
docker compose run --rm migrate python manage.py test --noinput
docker compose run --rm migrate python manage.py check_upgrade
docker compose run --rm migrate python manage.py check_roundtrip
```

`check_roundtrip` uses a disposable database with legacy accounts and a company.
It checks the original table names, roles and company name after rollback, then reapplies
the migrations. To revert stage one, run `python manage.py migrate registry zero`
using the stage-one code before switching to the old code. Back up the database first:
rolling back removes the registry tables and their records, including new contracts and inspections.

The registry comes from [PATCH-DataBase](https://github.com/STodorov17/PATCH-DataBase/tree/882b9ff28b1d864a44e79181b293a1c2447a6ab6).
All users and registry foreign keys share `accounts.User`. The stored municipal role
is `municipal_official`; the inspector demo login is still available. Companies can
have several representatives. A self-registered contractor gets a separate firm with
an unverified registration number. An administrator can associate an account with an
existing firm in Django admin. The prototype tables for reports, estimates and repairs
carry a `prototype_` prefix until those screens move to the registry in later stages.
The registry tracks contracts separately, confirms potential duplicates through moderation
and records inspections for individual task items.

## Running without Docker

- **Python 3.12**
- **PostgreSQL with PostGIS**, plus GDAL and GEOS libraries for GeoDjango
- Create the SQL roles `patch_app` and `patch_reader` as in `db/20-access.sh`. Run migrations as a database owner who can install the PostGIS extension.
- Git

## Run it locally

### 1. Get the code and install the packages

```bash
git clone https://github.com/PavelKalchishkov/PATCH.git
cd PATCH
python -m venv .venv
```

Activate the virtual environment:

- Windows: `.venv\Scripts\activate`
- macOS / Linux: `source .venv/bin/activate`

```bash
pip install -r requirements.txt
```

### 2. Create the database

Create an empty PostgreSQL database called `PATCH`, for example with `psql` or pgAdmin:

```sql
CREATE DATABASE "PATCH";
```

### 3. Create a `.env` file

In the project folder, create a file called `.env`. The app reads it on startup, and git ignores it.
At minimum, set your PostgreSQL password:

```env
DB_PASSWORD=your-postgres-password
```

Optional settings (the defaults are shown):

| Variable | Default | Purpose |
| --- | --- | --- |
| `DB_NAME` | `PATCH` | Database name |
| `DB_USER` | `postgres` | Database user |
| `DB_HOST` | `localhost` | Database host |
| `DB_PORT` | `5432` | Database port |
| `EMAIL_HOST_USER` | — | Gmail address used to send emails |
| `GMAIL_PASSWORD` | — | Gmail app password for that address |

Without the email settings, emails are not sent. They are saved as files in `sent_emails/`
instead, and the profile page shows the verification link directly.

### 4. Set up the tables and demo data

```bash
python manage.py migrate
python manage.py seed_patch
python manage.py seed_geography
python manage.py import_prices
```

`seed_patch` loads the damage catalog and four demo accounts:

| Role | Email | Password |
| --- | --- | --- |
| Admin | `admin@patch.local` | `admin12345` |
| Inspector | `inspector@patch.local` | `inspector123` |
| Citizen | `citizen@patch.local` | `citizen123` |
| Contractor | `contractor@patch.local` | `contractor123` |

These passwords are public, so only use the demo accounts locally. On a real server,
run `python manage.py seed_patch --catalog-only`.

### 5. Start the server

```bash
python manage.py runserver
```

Open <http://127.0.0.1:8000>.

## Good to know

- **Reporting needs a camera and location.** Browsers only allow these on `localhost` or over
  HTTPS. On your computer, `http://127.0.0.1:8000` works. A phone opening your computer's
  local IP over plain HTTP won't get the camera. To test on a phone, use the deployed site or
  an HTTPS tunnel.
- **Registry originals** are in private S3 storage. Older prototype uploads remain in `media/`.
- **Django admin** is at `/admin/` (log in with the admin account).
- **Error page previews** are at `/errors/<code>/` (for example `/errors/404/`) while `DEBUG` is on.
- **Prototype vision jobs** use placeholder detection and blurring. Stage 2 registry reports go directly to the municipal review queue. To run queued prototype jobs by hand:
  `python manage.py process_vision_jobs`.

## Translations

Bulgarian strings live in `locale/bg_translations.py`. After changing texts (requires GNU gettext):

```bash
python manage.py makemessages -l bg --ignore=.venv --ignore=_* --ignore=sent_emails --ignore=staticfiles
python locale/fill_bg.py
python manage.py compilemessages -l bg --ignore=.venv
```

`fill_bg.py` lists any strings that still have no translation.

## Project layout

| Folder | What's in it |
| --- | --- |
| `PATCH/` | Settings, URLs, error pages |
| `accounts/` | Users, roles, sign-up, email verification |
| `reports/` | Damage reports, confirmations, votes, anti-spam, photo quality checks |
| `damages/` | Damage catalog, detections, bill of quantities |
| `repairs/` | Repair tasks and their photos |
| `registry/` | PostGIS registry and database migrations |
| `vision/` | Placeholder damage detection and privacy blur |
| `templates/` | HTML templates |
| `static/css/app.css` | All styles |
| `locale/` | Bulgarian translations |
| [docs/](docs/README.md) | System documentation, development plans, reference data and deployment |
| [qa/](qa/README.md) | Manual scenarios, cross-application QA automation and release reports |
| `scripts/` | Data preparation and standalone acceptance and recovery tools |

## Deploying

The app runs on Railway. See the [Railway deployment guide](docs/deployment/railway.md) for the full steps.
