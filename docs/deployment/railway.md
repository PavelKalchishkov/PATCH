# Deploying PATCH on Railway

The Stage 1 schema requires PostGIS, the SQL roles `patch_app` and `patch_reader`, and GDAL/GEOS on the web service. Provision these and test the migrations in a separate Railway environment before deploying. The Dockerfile includes the native web dependencies.

For the application settings, `railway.json` holds the start command, `requirements.txt` the
packages and `.python-version` the Python version. Everything secret comes from Railway's
**Variables**, never from the code.

## 1. Put the code on GitHub (recommended)

Railway redeploys automatically on every push. From the project folder:

```bash
git init
git add .
git commit -m "PATCH: ready for Railway"
```

Create an **empty private** repository on GitHub, then push to it (GitHub shows the two commands).
`.gitignore` keeps `.env` (your passwords), `media/`, `sent_emails/` and `.venv/` out of git.

> Without GitHub: install the Railway CLI and run `railway up` in this folder instead.

## 2. Create the Railway project

1. On [railway.com](https://railway.com) → **New Project** → **Deploy from GitHub repo** → pick the repository.
2. In the same project: provision a PostgreSQL service with PostGIS installed and the registry roles initialized as in `db/20-access.sh`.
3. Open the web service → **Settings** → **Networking** → **Generate Domain**. You get
   `something.up.railway.app` with HTTPS (needed for the camera and location on phones).
4. Web service → right-click → **Attach volume**, mount path **`/data`**. Photos are stored
   there, so they survive redeploys.

## 3. Set the variables

Web service → **Variables** → add:

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (Railway offers it as a reference) |
| `DJANGO_SECRET_KEY` | a long random value, see below |
| `RESEND_API_KEY` | your Resend API key (step 4) |

Make the secret key on your PC and paste the output:

```bash
.venv/Scripts/python.exe -c "import secrets; print(secrets.token_urlsafe(50))"
```

Railway sets the rest by itself: `RAILWAY_PUBLIC_DOMAIN` (allowed host), `RAILWAY_VOLUME_MOUNT_PATH`
(photos go to `/data/media`), `PORT`, and `RAILWAY_ENVIRONMENT_NAME`, which switches `DEBUG` off.

Optional: `DEFAULT_FROM_EMAIL` (see step 4), `DJANGO_ALLOWED_HOSTS` for a custom domain
(comma-separated).

For registry, contractor proof and inspection photos, also configure private S3 storage:

| Variable | Purpose |
|---|---|
| `PATCH_S3_ENDPOINT` | HTTPS origin for the S3-compatible storage |
| `PATCH_S3_BUCKET` | Private bucket name |
| `PATCH_S3_REGION` | Bucket region |
| `PATCH_S3_KEY` | S3 access key |
| `PATCH_S3_SECRET` | S3 secret key (or `PATCH_S3_SECRET_FILE`) |
| `PATCH_S3_CA` | Optional CA bundle path for a private CA |

## 4. Email through Resend

Railway's Trial and Hobby plans **block SMTP**, so Gmail won't work there.

1. Sign up at [resend.com](https://resend.com) → **API Keys** → create one → paste it into
   `RESEND_API_KEY`.
2. Without your own domain, Resend only lets you send **from `onboarding@resend.dev` to the
   address you signed up with**. That's enough to test verification on your own account.
3. To email everyone: in Resend **Domains** → add a domain you own → add the DNS records it shows →
   then set `DEFAULT_FROM_EMAIL` to e.g. `PATCH <no-reply@yourdomain.bg>`.

If sending fails, the site says so ("couldn't be sent") instead of pretending it worked.

## 5. Deploy and create your admin

Railway builds and starts automatically (see [railway.json](../../railway.json)). On every start it runs, in order: database migrations,
`collectstatic`, loading the 14-type damage catalog (`seed_patch --catalog-only`, which creates **no**
demo accounts), importing and syncing the Excel price book (`import_prices`), loading the Ruse zones and streets idempotently (`import_ruse_geodata --deactivate-demo`), ensuring the superuser, then `gunicorn`.

### Create your administrator (dashboard only)

1. Web service → **Variables** → add:

   | Variable | Value |
   |---|---|
   | `DJANGO_SUPERUSER_EMAIL` | the email you'll sign in with |
   | `DJANGO_SUPERUSER_PASSWORD` | a strong password (at least 8 characters, not only numbers) |
   | `DJANGO_SUPERUSER_FULL_NAME` | your name (optional) |

2. **Deploy**. On start, `ensure_superuser` creates that account; the deploy log shows
   `ensure_superuser: administrator … created.`
3. Sign in on the site with that email and password.
4. **Delete `DJANGO_SUPERUSER_PASSWORD`** from the variables afterwards and deploy again. The
   account stays; the command never creates a second one or changes an existing password.

If you set the start commands in the dashboard instead of using the `Procfile`, add
`&& python manage.py ensure_superuser` to the end of the **Pre-deploy Command**.

**Alternatively, with the Railway CLI:** `railway login`, `railway link`, `railway ssh`, then
`python manage.py createsuperuser` inside the app.

## 6. Check it works

- Open the domain: the home page and the map load.
- Register a test citizen with the email you used for Resend → open the link in the email.
- On a phone: **Report damage** → the camera opens → take a photo → it's pinned on the map.

## Things to know

- **Costs:** the Trial is a one-time $5 credit for 30 days; trial data is deleted 30 days after
  it runs out. Hobby is $5/month including $5 of usage.
- **Registry originals** require a private S3 bucket and an HTTPS endpoint. Configure the `PATCH_S3_*` variables described in the [project README](../../README.md). The volume holds legacy prototype uploads.
- **Your local data stays local.** The online site starts empty apart from the damage catalog.
  Copying it over is possible with `pg_dump`/`pg_restore` plus the `media/` folder and the private S3 objects.
- **Logs:** web service → **Deployments** → **View logs**. Errors show up there.
- **District and street lookup** uses the PostGIS geography loaded for the deployment. Run `python manage.py seed_geography` for the synthetic Ruse demo.
