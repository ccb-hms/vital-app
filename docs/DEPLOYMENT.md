# Deploying VITAL

VITAL is a standard Flask WSGI application. The entry point is `app:app`,
served with `src/vital` as the working directory, so any host that can run
a Python WSGI app behind HTTPS will do: a VM with gunicorn and nginx, a
container platform, or a managed host. We run it on Posit Connect, and
[`DEPLOYMENT_POSIT_CONNECT.md`](DEPLOYMENT_POSIT_CONNECT.md) covers the
Connect-specific steps; nothing in the app requires Connect.

Placeholders in angle brackets (`<app-url>`) stand for your own values.

## What every host must provide

| Requirement | Why |
|---|---|
| **Python 3.11+** | The app and its dependencies target it |
| **HTTPS** | Canvas only launches tools over HTTPS, and the session cookie is `Secure; SameSite=None` so it survives inside the Canvas iframe |
| **Exactly one app process** (threads are fine) | The tutor's short-term conversation memory lives in the process. With several processes, a student's next message can land on another one and lose recent context |
| **A persistent directory outside the app directory** | Lectures, embeddings and chat transcripts live in one SQLite file there. Most hosts replace the app directory on every deploy |
| **Exactly one trusted reverse proxy in front** | The app trusts one hop of `X-Forwarded-For/-Proto/-Host/-Prefix`; `X-Forwarded-Proto: https` is what makes LTI state cookies `Secure` |
| **Outbound HTTPS** to your LLM endpoint, Canvas and Panopto | Chat, embeddings, LTI key fetches |
| **Environment variables** for configuration and secrets | The app is configured entirely by environment; see `.env.example` |

Capacity is not a concern at one process: the only slow endpoint is `/chat`
(a few seconds of LLM latency), and one process with a handful of threads
serves a full class of students asking questions.

## Environment variables

Set these in the server environment (a systemd unit, the container's env,
or your host's settings panel). `.env.example` lists every variable with
comments.

| Variable | Required in production | Purpose |
|---|---|---|
| `VITAL_PRODUCTION` | **yes**, set `true` (automatic on Posit Connect) | Turns on the safety checks: the app refuses to boot without `FLASK_SECRET` or with a missing or relative `VITAL_DATA_DIR` |
| `FLASK_SECRET` | **yes** | Session signing; must be identical across threads and restarts |
| `VITAL_DATA_DIR` | **yes** | Absolute path of the persistent directory holding `vital.db` |
| `AZURE_OPENAI_ENDPOINT` + `AZURE_OPENAI_API_KEY` (or `OPENAI_API_KEY`) | yes | LLM + embeddings. Use an endpoint your institution has approved for student data |
| `CHAT_DEPLOYMENT` / `EMBED_DEPLOYMENT` | recommended | Model names (defaults: gpt-4.1-nano / text-embedding-3-small) |
| `ADMIN_PASSWORD` | yes, for admin access | Enables password login for the admin dashboard; unset means no admin login at all |
| `CHAT_AUTH_MODE` | recommended: `log` first, then `enforce` | `off` / `log` / `enforce` an LTI session on `/chat` |
| `SQLITE_JOURNAL_MODE` | only on NFS | Set to `DELETE` when the database is on NFS |
| `VITAL_TIMEZONE` | optional | Instructor-facing timestamps (default America/New_York) |
| `PANOPTO_SERVER` | yes | Your Panopto host, for example `your-institution.hosted.panopto.com` |
| `VITAL_SURVEY_URL`, `VITAL_REPORT_URL` | optional | End-of-video survey pop-up and "Report a Problem" link; both off when empty |
| `LTI_PRIVATE_KEY_PEM`, `LTI_KID` | for Canvas | The tool's signing key and its key id |
| `LTI_REGISTRATION_JSON` | recommended for Canvas | Platform registration (client ids + deployment ids) as one JSON value, so courses can be added without a redeploy |
| `LTI_LAUNCH_URL` | **yes** for Canvas | The redirect_uri handed to Canvas; must match a Redirect URI on the Developer Key byte for byte |
| `LTI_NONCE_SKIP_ISS` | leave unset | Escape hatch only; see LTI notes |
| `LOG_LEVEL` | optional | Default `INFO` |

## Example: gunicorn behind nginx

Install the app and its server:

```bash
python3 -m venv /opt/vital/.venv
/opt/vital/.venv/bin/pip install -r src/vital/requirements.txt
```

Run it with one worker and several threads (the one-process requirement
above), bound to localhost so only the proxy can reach it:

```bash
cd /opt/vital/src/vital
/opt/vital/.venv/bin/gunicorn --workers 1 --threads 8 --timeout 120 \
  --bind 127.0.0.1:8000 app:app
```

The reverse proxy terminates HTTPS and forwards the headers the app relies
on. A minimal nginx location:

```nginx
location / {
    proxy_pass         http://127.0.0.1:8000;
    proxy_set_header   Host              $host;
    proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header   X-Forwarded-Proto $scheme;
    proxy_set_header   X-Forwarded-Host  $host;
    proxy_read_timeout 120s;
}
```

To serve VITAL under a sub-path such as `/vital/`, proxy that location
instead and add `proxy_set_header X-Forwarded-Prefix /vital;` so generated
URLs carry the prefix. Pin `LTI_LAUNCH_URL` either way.

Run gunicorn under a process manager (systemd, supervisord, your container
runtime) so it restarts on failure and on reboot, and put the environment
variables in that manager's configuration, not in a file inside the app
directory.

## First start and updates

On first start the app creates the schema inside `VITAL_DATA_DIR`
automatically. Register lectures through `/admin/`.

To update, replace the code and restart the process. The database is
untouched because it lives outside the app directory. After any update,
open `/admin/` and check the **Database Health** card shows the same
lecture and turn counts as before.

## Troubleshooting: "I don't see vital.db in my directory"

The authoritative answer is always the admin dashboard's **Database Health
card** ("Database file" row) or the startup log line `VITAL database: ...`.
Both state the exact path the running app resolved. If that path is not the
directory you expect, the usual causes:

- **SFTP chroot**: an SFTP client's `/` is often your home directory or an
  SFTP jail, not the server's real filesystem root. Confirm the real path on
  the server.
- **`~` in the path**: expands to the home directory of the user the app
  runs as, not yours.
- **A relative path**: would land inside the app directory and be lost on
  the next deploy. With `VITAL_PRODUCTION=true` the app refuses to start
  with one.

The app creates missing directories itself (`mkdir -p`), so a mistyped path
does not fail. It builds a parallel tree at the location it was given. If
content was ingested while the path was wrong, fix the variable, restart,
and re-register the content.

Once the location is right, `ls` shows `vital.db` plus `vital.db-wal` and
`vital.db-shm` sidecars. Those are SQLite's WAL journal, normal and
required; never delete them while the app runs. If the directory is on NFS,
set `SQLITE_JOURNAL_MODE=DELETE`, because WAL is unsafe on NFS.

## Backup

Safe while the app is live (works under WAL):

```bash
sqlite3 /var/lib/vital/vital.db ".backup /var/lib/vital/backup-$(date +%Y%m%d).db"
```

Restore: stop the app, copy the backup over `vital.db`, start the app.

The database holds student chat transcripts keyed by Canvas user id. Treat
backups with the same care as any student record, and decide on a
retention period for your institution.

## Size expectations and monitoring

The admin dashboard's **Database Health** card shows the database path,
file size, journal mode, and row counts. Expected scale:

- Embeddings dominate: ~6 MB per 1,000 snippets (1536-dim float32). A full
  course (dozens of lectures) is tens of MB.
- Chat turns are text: ~1 KB per turn. Thousands of student turns per
  semester is single-digit MB.

If the file grows unexpectedly, reclaim space after bulk deletions with
`sqlite3 vital.db 'VACUUM;'` (offline).

Logging: the app logs to stderr. `log.info` lines (for example a validated
LTI launch) appear at the default `LOG_LEVEL=INFO`; a successful launch
logs only at INFO, so a quieter level makes a working launch
indistinguishable from one that never arrived.

## Canvas LTI 1.3 setup

### 1. Generate the tool's signing key

```bash
python scripts/generate_lti_key.py
```

It prints one long line (escaped newlines, so it fits single-line
environment fields) and a suggested key id. Set them as
`LTI_PRIVATE_KEY_PEM` and `LTI_KID`. Do not commit the key.

### 2. Get a Developer Key from your Canvas admin

The Client ID is **issued by Canvas**, not chosen by you, and it is bound to
a Developer Key that stores this app's URLs. So the order is:

1. **Canvas admin** creates an LTI Developer Key using this app's URLs:
   - OIDC login / initiation: `<app-url>/lti/login`
   - Target link URI **and** Redirect URI: `<app-url>/lti/launch`
   - Canvas accepts several Redirect URIs, one per line. Listing both
     `<app-url>/lti/launch` and `<app-url>/lti/login` is harmless and makes
     the tool work whichever leg the key names, because both routes accept
     the id_token callback. `LTI_LAUNCH_URL` must equal whichever one is
     registered, byte for byte.
   - Public JWKS URL: `<app-url>/.well-known/jwks.json`

   Then they turn the key **ON** and hand back the **Client ID**. If the app
   moves to a new URL, the key must be edited, not reused as-is.
2. **You** give the instructor that Client ID.
3. **Instructor** adds the app to their course: Settings -> Apps -> View App
   Configurations -> +App -> By Client ID, paste it, Install.
4. **Canvas** then shows a **Deployment ID** for that installation
   (Settings -> Apps -> the app's gear -> Deployment ID). The instructor
   sends it to you.

### 3. Register the client id and deployment ids

Copy `src/vital/tool_conf.example.json` to `src/vital/tool_conf.json`
(gitignored), fill in the client id and deployment id, then print the
registration as one line:

```bash
python scripts/lti_registration_env.py
```

Set the output as `LTI_REGISTRATION_JSON` and restart. Until a deployment
id is registered, launches from that course are rejected: an unknown
deployment id is exactly what the LTI spec expects a tool to refuse.

To add another course later, append its deployment id and update the
variable; no code deploy is needed:

```bash
python scripts/lti_registration_env.py --add-deployment 12345:abcdef0123
```

If `LTI_REGISTRATION_JSON` is unset, the app falls back to reading
`tool_conf.json` from disk (path overridable with `LTI_TOOL_CONF`). That
file references key files by absolute path, and they must then exist on the
server or every launch fails. The environment-variable route avoids key
files entirely.

### 4. Verify before involving Canvas

```bash
curl -s <app-url>/.well-known/jwks.json
```

Expect JSON with one key whose `kid` matches `LTI_KID`. A 500 means the PEM
did not survive the paste; regenerate it. Read the body to tell the cases
apart: "Missing LTI_PRIVATE_KEY_PEM" means the variable is unset, while the
readable "not fully configured for Canvas yet" page means the value is
present but unusable.

This key is only used for tool-signed service calls; Canvas launches are
verified with *Canvas's* key. The endpoint must still answer, because the
Developer Key's JWKS URL is validated.

### LTI notes

- **Which issuer Canvas sends.** Instructure-hosted Canvas instances with a
  vanity domain (`canvas.your-institution.edu`) may identify themselves in
  the `iss` claim as `https://canvas.instructure.com`. Register a
  `canvas.instructure.com` block and keep the vanity-domain block as a
  hedge; the example file has both.
- **Unknown deployment.** When a launch is refused with `Unable to find
  deployment`, the app logs the claimed `iss`, `aud` (client id) and
  `deployment_id` on the next line. That is the fastest route to the id that
  needs registering.
- **Key id.** The `kid` Canvas sees must match the key the tool signs with;
  a mismatch produces silent launch failures.
- **URL prefix.** Generated URLs follow the proxy's `X-Forwarded-Prefix`
  (or a `SCRIPT_NAME` set by the server). Pin `LTI_LAUNCH_URL` rather than
  relying on either.
- **Nonce errors.** Failed launches return 403. If all launches start
  failing with nonce errors (Canvas-iframe cookie partitioning can break
  session-backed nonce storage), set
  `LTI_NONCE_SKIP_ISS=https://canvas.instructure.com` as a temporary escape
  hatch and investigate. It weakens replay protection, so remove it again.

## Chat auth rollout

Start with `CHAT_AUTH_MODE=log` and watch the app log for
`/chat without an LTI session` warnings while real students use it. When it
is quiet, switch to `enforce`. This avoids locking out a live course if the
session cookie does not survive the Canvas iframe, while making sure the
LLM-backed `/chat` endpoint is not left open to anonymous callers.

## Local development

```bash
python3 -m venv .venv && .venv/bin/pip install -r src/vital/requirements.txt -r requirements-dev.txt
cp .env.example src/vital/.env   # set VITAL_PRODUCTION=false, FLASK_SECRET, one LLM credential set
cd src/vital && ../../.venv/bin/python app.py
```

The database defaults to `src/vital/data/vital.db` (gitignored). Run the
tests from the repo root with `.venv/bin/pytest`.
