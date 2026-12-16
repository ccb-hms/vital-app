# Deploying VITAL on Posit Connect (optional)

VITAL runs on any WSGI host; [`DEPLOYMENT.md`](DEPLOYMENT.md) is the main
guide and everything in it applies here too. This page covers only what is
different on Posit Connect. Placeholders in angle brackets (`<APP-GUID>`,
`<server-nickname>`) stand for your own values.

## What Connect handles for you

- Connect is the WSGI server and the HTTPS reverse proxy, so you do not run
  gunicorn or nginx. It serves `app:app` from `src/vital/manifest.json`,
  which is used only by Connect.
- Connect is detected automatically (`POSIT_PRODUCT` / `RSTUDIO_PRODUCT`),
  so the production safety checks are on without setting
  `VITAL_PRODUCTION`.
- Environment variables go in the content item's **Vars** tab. They persist
  across redeploys; the deployed bundle does not, so `VITAL_DATA_DIR` must
  point outside it. Ask the Connect admin for a directory on **local disk**
  (for example `/app-data/vital`) writable by the content's RunAs user. If
  only NFS is available, also set `SQLITE_JOURNAL_MODE=DELETE`.

## Runtime settings: one process

On the content item, open the **Runtime** tab and set:

| Setting | Value | Why |
|---|---|---|
| **Min processes** | `1` | Keeps one copy warm, so the first student of the day skips the cold start |
| **Max processes** | `1` | Required for conversation memory, as on any host |

## First deploy

```bash
rsconnect deploy api ./src/vital -n <server-nickname> --title VITAL
```

Then set the environment variables from [`DEPLOYMENT.md`](DEPLOYMENT.md) on
the content item and the runtime settings above, and note the content GUID
the deploy printed.

## Updates: always redeploy in place

```bash
rsconnect deploy api ./src/vital -n <server-nickname> --app-id <APP-GUID>
```

`--app-id` updates the existing content item, keeping its URL, GUID, env
vars and database. Deploying without it mints a separate content item each
time, which is how Canvas ends up pointing at a stale deployment while fixes
land in a new one. The deploy record in `src/vital/rsconnect-python/`
(untracked, per-machine) also carries this binding; `--app-id` makes it
explicit.

Identify the target by its GUID, which is unambiguous, rather than by a
numeric id or a title; a server accumulates similarly named items over time.
List them with:

```bash
rsconnect content search -n <server-nickname> --title-contains VITAL
```

`-n <server-nickname>` selects a saved server by nickname. Do not use
`--server <server-nickname>`: `--server` expects a URL, and handing it a
nickname fails with the misleading "Unable to infer Connect server type and
setup server." Saved server credentials live in rsconnect-python's own
config directory on your machine, never in the repo.

`rsconnect` applies `--title` to whatever item `--app-id` names, so passing a
title belonging to a different app renames the one you are deploying to.
Omit `--title` on an update.

## Content access must allow anonymous visitors

If the content item's access is "All users - login required"
(`access_type: logged_in`), every request must carry a Connect login. A
student clicking the Canvas link gets Connect's "Unauthorized" page (served
with a 404 status), never the app, and nothing appears in the app log
because the request never reaches it. Testing from a browser already signed
in to Connect hides this completely, and `curl` from a machine with no
Connect session cannot probe the LTI endpoints for the same reason.

Set access to **"Anyone, no login required"** (`all`). The LTI launch itself
authenticates the student, and `CHAT_AUTH_MODE=enforce` is the control that
then requires a valid launch on `/chat`. This also avoids a second failure:
Canvas sends the OIDC initiation as a POST, and a POST bounced through an
SSO redirect can lose its body.

## Admin sign-in with Connect identity

Besides `ADMIN_PASSWORD`, the admin dashboard can trust Connect's
authenticated-user header. Set `TRUST_POSIT_CONNECT_AUTH=true` only on
Connect, where the proxy strips client-supplied copies of the
`RStudio-Connect-Credentials` header; anywhere else the header is
spoofable. With it on, any user Connect authenticates for this content is
treated as admin, so pair it with access settings that admit only
instructors to the admin URL, or keep using the password.

## Connect specifics worth knowing

- **One-line Vars.** The Vars field takes a single line, which is why
  `scripts/generate_lti_key.py` prints the PEM with escaped newlines and
  `LTI_REGISTRATION_JSON` holds the registration as one JSON line.
- **URL prefix.** Connect sends no `X-Forwarded-Prefix`; it sets the WSGI
  `SCRIPT_NAME` to the content's vanity path directly, which is why
  `url_for(..., _external=True)` still produces `https://.../<prefix>/...`.
  `X-Forwarded-Proto: https` is present and is what makes LTI state cookies
  `Secure; SameSite=None`. Pin `LTI_LAUNCH_URL` all the same.
- **Logging.** Connect's runtime installs a root log handler before
  importing the app, so `logging.basicConfig()` alone is a no-op there. The
  app sets the root level explicitly, which is why `log.info` lines (such
  as a validated LTI launch) reach the job log.
- **Missing `tool_private_key.pem`.** If launches die with a
  FileNotFoundError for a `.pem` path, the app is reading a bundled
  `tool_conf.json` that references key files, and `*.pem` is never in the
  bundle. Set `LTI_PRIVATE_KEY_PEM`, `LTI_KID` and `LTI_REGISTRATION_JSON`
  as described in [`DEPLOYMENT.md`](DEPLOYMENT.md#canvas-lti-13-setup) and
  restart; the environment-variable route needs no key files.
