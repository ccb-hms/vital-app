# VITAL

**VITAL** is a Flask lecture-companion app: Panopto lecture playback
embedded in Canvas, paired with a pause-activated tutoring chatbot whose
answers are grounded in the course's own transcripts and documents.

Students watch a lecture, pause, and ask questions; the tutor picks a
pedagogical move (probe, hint, explain, answer, redirect, ...) and searches
the course corpus when it needs evidence. Instructors register lectures,
upload materials, and read engagement insights on an admin dashboard.

## The two entry points

- **Canvas (LTI 1.3)** → the student experience: lecture dashboard →
  embedded Panopto player + chat (`/dashboard`, `/watch/<id>`, `/chat`).
- **Direct app URL** → the instructor experience: content management and
  insights (`/admin/`).

## How it works

- **One SQLite file** holds everything — lectures, transcript snippets with
  their embedding vectors and an FTS5 keyword index, per-student
  conversations, and full chat transcripts. It lives OUTSIDE the app
  directory on persistent storage (see the deployment guide).
- **Retrieval** is hybrid: exact cosine over float32 vectors (numpy) blended
  with FTS5 keyword rank, plus a course-timeline bias that prefers material
  from at-or-before the student's playhead position.
- **The tutor** is an agentic tool-calling loop: one model call chooses a
  pedagogical move and writes the reply, calling `search_course_content`
  only when the answer should be grounded — at most 2 search rounds per
  turn, so replies stay fast.
- **Insights** are computed from the logged chat turns: per-lecture stats
  (instant) and an on-demand LLM summary for the instructor.

## Repository layout

```text
src/vital/
  app.py            assembly: config, CSP, entry-point routing
  admin_routes.py   instructor: ingest, delete, health card, insights
  viewer_routes.py  student: dashboard, player page, POST /chat
  lti_routes.py     LTI 1.3: OIDC login, launch validation, JWKS
  storage.py        the single SQLite layer (schema, pragmas, queries)
  ingest.py         VTT/SRT/PDF/DOCX parsing, chunking, embedding, summaries
  retrieval.py      hybrid vector+keyword search with temporal bucketing
  tutor/            agentic tutor: engine, conversations, memory
  analytics.py      instructor-facing stats and LLM summaries
  shared/           env, llm client, security (CSRF), panopto helpers
  templates/ static/
tests/              pytest suite
docs/               architecture, deployment, educational model
```

## Running it

VITAL is a standard WSGI app (`app:app` in `src/vital`), so it runs on any
host that can serve Flask behind HTTPS. Local development:

```bash
python3 -m venv .venv
.venv/bin/pip install -r src/vital/requirements.txt -r requirements-dev.txt
.venv/bin/pytest
cd src/vital && ../../.venv/bin/python app.py
```

Production, for example with gunicorn behind an HTTPS reverse proxy:

```bash
cd src/vital && gunicorn --workers 1 --threads 8 --bind 127.0.0.1:8000 app:app
```

[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) covers the requirements every
host must meet, Canvas LTI setup, backups and monitoring. We run VITAL on
Posit Connect, and
[`docs/DEPLOYMENT_POSIT_CONNECT.md`](docs/DEPLOYMENT_POSIT_CONNECT.md) has
the Connect-specific steps; Connect is optional.

Configuration is entirely environment-driven; every variable is documented
in [`.env.example`](.env.example).

## Key documents

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — how the system is organized and how requests flow
- [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) — host requirements, configuration, Canvas LTI setup, backup, monitoring
- [`docs/DEPLOYMENT_POSIT_CONNECT.md`](docs/DEPLOYMENT_POSIT_CONNECT.md) — optional: deploying on Posit Connect
- [`docs/EDUCATIONAL_MODEL.md`](docs/EDUCATIONAL_MODEL.md) — the tutoring and learning design rationale
- [`docs/ADMIN_GUIDE.md`](docs/ADMIN_GUIDE.md) — instructor walkthrough

## Core technologies

Flask · SQLite (FTS5 + float32 vector blobs) · numpy retrieval ·
OpenAI / Azure OpenAI · Panopto Embed API · Canvas LTI 1.3 (pylti1p3) ·
any WSGI server (gunicorn, Posit Connect, ...)
