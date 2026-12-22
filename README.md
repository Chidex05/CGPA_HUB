# CGPA Hub

A GPA and CGPA calculator with academic resources for Nigerian university students.

## Run locally

Install dependencies, configure the local database, then start the app:

```powershell
py -3.12 -m pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env with your existing Neon connection string, stable SECRET_KEY,
# and Brevo email settings.
py -3.12 app.py
```

Keep `.env` or `.env.local` on your machine; both are ignored by Git. The app
loads `.env.local` first, then fills in any missing values from `.env`, even
when launched from another working directory. With
a PostgreSQL URL, local startup checks connectivity using a read-only query and
skips schema initialization and migrations. It does not create, migrate, or
reset accounts. A stable `SECRET_KEY` is required with PostgreSQL so admin
sessions and pending email-verification codes remain valid across restarts.
Open `http://127.0.0.1:5000/admin/` and use your existing admin
credentials. Student sign-in is available at `/student/login`.

Student verification and newsletter delivery use the existing Brevo SMTP API
integration. Set `BREVO_API_KEY` and `EMAIL_FROM` in `.env` (or your hosting
environment); `EMAIL_FROM` must be a sender address verified in Brevo. When
email delivery fails, the student account remains unverified and its
verification record is retained. The student can sign in to request a fresh
verification code after email delivery is configured.

The admin sign-in form's **Remember me for 30 days** option keeps the signed
session cookie persistent for 30 days. Leave it unchecked to end the session
when the browser closes. The password itself is never stored in the session.

Normal development fails clearly if `DATABASE_URL` is missing. To use the
existing local SQLite database without loading a Neon URL from `.env`, use
`.\run_local_ai.ps1`. It temporarily pins `DATABASE_URL` to whitespace (the
app trims it after dotenv loading), explicitly opts into SQLite and private
local video storage, and restores the current PowerShell process environment
when the app exits. It does not change `.env` or the normal PostgreSQL startup
path. Automated tests use a separate temporary SQLite directory.

Only run `flask --app app admin create-admin` after intentionally initializing
a new database and creating its first administrator. It updates the password
if that username already exists, so do not use it to troubleshoot access to an
existing account.

## Deploying PostgreSQL on Vercel

The app is configured for Vercel's Flask runtime. Its build script copies
`static/` assets into `public/static/`, where Vercel serves them from its CDN.
The app connects to PostgreSQL through `psycopg`, so it can use Supabase,
Neon, or another PostgreSQL provider. It does not require a provider-specific
SDK or authentication API.

### CGPA Hub routes

The standalone CGPA Hub provides `/`, `/gpa`, `/cgpa`, `/dashboard`,
`/grade-predictor`, `/blog`, and `/faq`. For Vercel Preview deployments,
configure an isolated database URL in the Preview environment rather than
reusing the Production database URL.

1. Connect a managed PostgreSQL database to your Vercel project. For Neon, you
   can use the Vercel Marketplace integration and its pooled connection string.
   For Supabase, open **Connect** and choose the **Transaction pooler** URI;
   keep `sslmode=require`. URL-encode special characters in the password.
2. In Vercel **Project Settings → Environment Variables**, configure:
   - `DATABASE_URL`: the complete pooled PostgreSQL connection URI.
   - `SECRET_KEY`: a strong, randomly generated secret.
   - `SESSION_COOKIE_SECURE`: `true`.
   - `BREVO_API_KEY`: the API key from the Brevo account.
   - `EMAIL_FROM`: an email sender address verified in Brevo.

   To enable persistent blog image uploads from the admin panel, also set
   Cloudinary credentials:
   - `CLOUDINARY_CLOUD_NAME`
   - `CLOUDINARY_API_KEY`
   - `CLOUDINARY_API_SECRET`

   Or set `CLOUDINARY_URL`. Image upload dependencies are loaded only when an
   admin uploads an image; the public pages and analytics do not depend on
   Cloudinary being configured.

   Set these for Production. If you deploy Preview builds, connect a separate
   database or database branch and use its own `DATABASE_URL` so previews cannot
   change production data.
3. Deploy the project. With `DATABASE_URL` set, startup checks PostgreSQL
   connectivity but deliberately skips schema initialization and migrations.
   Use the existing database and confirm its required tables are present before
   deploying; the app does not reset or recreate accounts.
4. Link this local project with `vercel link`, then create the production admin
   account from PowerShell:

   ```powershell
   vercel env run --environment production -- py -3.12 -m flask --app app admin create-admin
   ```

   The command prompts for the username and password without adding either to
   source control. Open `https://your-domain/admin` to sign in.

### Temporary Vercel error diagnostics

The app temporarily writes sanitized startup and unhandled-request error details
to standard error, which Vercel captures in function logs. Each entry includes
an incident ID, exception type, redacted message, and source locations. Request
failures return a generic 500 with the incident ID in the `X-Error-ID` response
header. Request bodies, headers, query strings, and stack-frame locals are not
logged. Remove the diagnostic logger, error handler, and startup logging wrapper
from `app.py` after identifying and fixing the production error.

The app disables Psycopg's automatic prepared statements for compatibility
with transaction poolers, including Supabase's. Never commit database URLs,
passwords, or session secrets. Admin accounts, content, and analytics are
stored in PostgreSQL when `DATABASE_URL` is set; the Vercel filesystem is not
used for persistent database storage. Data already saved in a local SQLite
database is not copied automatically to PostgreSQL. Export or back up any
local edits you need before switching production over.

## Admin workspace

The admin panel includes:

- An overview of published articles, drafts, and page views.
- Blog post creation, editing, featuring, draft/publish controls, and deletion.
- Editable home-page and blog copy, site announcements, branding, footer text,
  and the footer Bible verse and reference. Open **Website settings** in the
  admin dashboard to edit the verse and reference or toggle its visibility.
- 30-day page-view totals and popular pages.

The first run seeds the blog with six original guides and five student resource
articles. Existing databases receive the five new articles once, without
overwriting posts already in the CMS. The editor supports Academic Guides,
CGPA Problem Solving, Student Corner, Study & Productivity, and CGPA Hub
Updates categories, as well as an optional privacy-enhanced YouTube embed.
Locally, posts and settings are stored in `instance/cgpa_hub.sqlite3`, which is
intentionally excluded from Git. Back up this file to preserve local admin
accounts, posts, settings, and analytics.

Analytics are aggregate page counts only. The app does not store visitor names,
accounts, IP addresses, or individual browsing histories.

## AI Video Studio and AI Learning

The admin-only Studio is available at `/ai-studio`. Administrators can create
and edit script drafts, upload private MP4/WebM videos, inspect and preview
them, add lesson descriptions, summaries, objectives, subjects, categories,
learning paths and quizzes, then approve and publish lessons. Approval alone
does not make a video visible to students. Only published lessons appear at
`/ai-learning`, which requires a verified student session. Student quiz scores
and lesson completion are stored against the authenticated student's ID.
Starting a lesson records private in-progress state for that student; quiz
completion records the score and completion timestamp. Administrators can edit
or delete script drafts and manage video/lesson/quiz publishing in the Studio.

Live AI generation is not connected; scripts are saved locally or in the
configured database and are not sent to an AI service. Generation history
intentionally contains no placeholder jobs. The provider-independent
`ai_lesson_drafting.py` contract defines script drafting, lesson drafting, quiz
generation and future video generation capabilities; each reports a clear
unavailable error until an actual provider is configured. Manual editing does
not depend on an AI provider.

Studio storage is **disabled by default**, including in production. Local
storage is enabled only when both `APP_ENV=development` (or the isolated test
mode) and `AI_STUDIO_STORAGE_BACKEND=local` are explicitly set. Vercel always
disables local storage, even if those settings request it. An explicitly
configured R2 backend can be used on serverless deployments.
For local development, use the repository launcher rather than setting only
the storage variables. It also prevents dotenv from loading a configured
PostgreSQL URL:

```powershell
.\run_local_ai.ps1
```

The student dashboard links directly to the student-only AI Learning hub at
`http://127.0.0.1:5000/ai-learning`. Administrators can open the separate
AI Studio from the Admin Dashboard sidebar at `http://127.0.0.1:5000/ai-studio`.
The Studio remains available when storage is disabled, but editing and uploads
require the explicit local-development settings above or configured private
R2 storage.

When enabled locally, video files and script drafts are stored under the
ignored `instance/ai_studio/` directory. Lesson metadata, quizzes and progress
use the configured database. Uploads are
limited to 25 MiB per file; the corresponding request limit allows 128 KiB for
multipart overhead. Script requests are limited to 64 KiB and script content
to 20,000 characters. Local storage defaults to at most 20 Studio assets and
512 MiB total, including media and metadata. Adjust these positive-integer
settings before starting the app if needed:

- `AI_STUDIO_MAX_ASSETS`
- `AI_STUDIO_MAX_STORAGE_BYTES`

Quota checks and writes are serialized across threads and processes. The Studio
never deletes existing assets automatically; an exhausted quota rejects new
content.

Only `.mp4` and `.webm` uploads are supported. Uploads are rejected unless
`ffprobe` is available on `PATH` or `AI_STUDIO_FFPROBE_PATH` points to it.
`ffprobe` inspects the container and video stream; this does not guarantee
complete decodability, perform malware scanning, or make approved media public.
Vercel's default Function request body limit is 4.5 MB, below the Studio's
25 MiB upload limit. Its 20 MiB request-body option is currently a beta and
still does not accommodate the full Studio limit. Use a host that supports the
configured upload size or implement direct-to-R2 uploads before accepting
Studio video uploads through Vercel.
For persistent private media, explicitly configure the S3-compatible Cloudflare
R2 backend and its server-side credentials. Create a private bucket and a
bucket-scoped access key with object read, write and delete permissions; do not
enable public bucket access. In Cloudflare, create the R2 bucket, leave public
access disabled, create an R2 API token restricted to that bucket with object
read/write/delete permissions, and add its access key ID and secret to the
server's environment settings (never to browser/client variables). Set the
account ID and bucket name there as well:

- `AI_STUDIO_STORAGE_BACKEND=r2`
- `CLOUDFLARE_R2_ACCOUNT_ID`
- `CLOUDFLARE_R2_ACCESS_KEY_ID`
- `CLOUDFLARE_R2_SECRET_ACCESS_KEY`
- `CLOUDFLARE_R2_BUCKET`

The app does not silently fall back to local or public storage when R2 is
unconfigured or unavailable. Student playback redirects to a signed R2 URL
that expires after five minutes. Local storage remains an explicit
development-only option and is not suitable for Vercel or multi-instance
production use. After configuring the project dependencies and a dedicated
private test bucket, run the isolated live check from PowerShell with:

```powershell
.\.venv\Scripts\python.exe tests\r2_integration.py
```

The check uploads a uniquely named temporary object, verifies retrieval using
a signed URL without printing it, deletes the object, and verifies it is gone.
It is a live-service test only when the four R2 environment variables above
are configured; without them it exits without attempting a connection.

This repository did not contain a checked-in, usable migration chain for the
existing PostgreSQL database. The additive SQL migration is
`migrations/versions/20261203_ai_learning.sql`. Review and apply it manually
to the intended database after confirming the existing `students(id)` table;
the application deliberately does not run PostgreSQL schema changes at
startup. Follow [the PostgreSQL preflight, apply, verification and rollback
procedure](./migrations/AI_LEARNING_POSTGRES.md) before applying it. SQLite
test fixtures apply the same SQL migration explicitly. For the local SQLite database only, first run `.\run_local_ai.ps1` once to
create the ordinary local tables, then stop it. In PowerShell, explicitly
opt into SQLite and run the local-only preparation command:

```powershell
$env:DATABASE_URL = " "
$env:CGPA_HUB_ALLOW_SQLITE = "true"
py -3.12 prepare_local_ai.py
```

`prepare_local_ai.py` opens only `instance/cgpa_hub.sqlite3` with SQLite; it
does not load `.env`, connect to PostgreSQL, or apply any production migration.
It refuses a non-empty `DATABASE_URL` or missing SQLite opt-in, checks that
`students.id` is an integer key, applies the existing additive migration,
checks the resulting tables and foreign keys, and idempotently reconnects
validated legacy video metadata to its existing media file. It never replaces
an existing database row or edits script drafts, metadata, or media files. Run
`.\run_local_ai.ps1` again to use the Studio and Learning routes. The AI tables
are not created automatically at application startup.

FFmpeg/ffprobe is a free, open-source inspection utility. The app requires
ffprobe for uploads and validates the declared format, container and video
stream before saving. Inspection does not guarantee complete decodability or
perform malware scanning.

No external AI provider is configured, so AI-assisted drafting and video
generation are unavailable. The Studio's manual script editor is the
non-AI fallback. Hugging Face's current Inference Providers pricing page says
free users receive no inference credits. CogVideoX is a possible self-hosted
open-source route, but its published model requirements include a 5 GB
minimum-GPU-memory configuration for the 2B model, and its model license
requires commercial-use registration. Neither is a verified zero-cost
provider for this deployment, so no generator is integrated or advertised as
available. See [Hugging Face inference pricing](https://huggingface.co/docs/inference-providers/en/pricing),
the [CogVideoX project](https://github.com/zai-org/CogVideo), and its
[model license](https://github.com/zai-org/CogVideo/blob/main/MODEL_LICENSE).
