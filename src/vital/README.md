# VITAL application package

This directory is the deployable runtime application for **VITAL**: a
standard Flask WSGI app whose entry point is `app:app`, served with this
directory as the working directory. See
[`../../docs/DEPLOYMENT.md`](../../docs/DEPLOYMENT.md) for the deployment,
update and persistence guide.

## What lives here

- `app.py` — Flask entrypoint and app configuration
- `admin_routes.py` — instructor dashboard: ingestion, insights, health
- `viewer_routes.py` — student dashboard, lecture viewer, chat endpoint
- `lti_routes.py` — Canvas LTI 1.3 routes
- `storage.py` — the single SQLite layer (all tables, all queries)
- `ingest.py` — transcript/document parsing, chunking, embedding, summaries
- `retrieval.py` — hybrid vector + keyword search with temporal bucketing
- `tutor/` — the agentic tutoring engine and conversation state
- `analytics.py` — instructor insights (stats + LLM summaries)
- `shared/` — env, LLM client, CSRF, Panopto URL helpers
- `templates/`, `static/` — Jinja templates and front-end assets
- `tool_conf.example.json` — template for the Canvas LTI registration
- `manifest.json` — used only by Posit Connect's `rsconnect` deploy tool

The database itself does NOT live here: it sits at `$VITAL_DATA_DIR/vital.db`
outside this directory, because most hosts replace it on every deploy.

## Quick start

```bash
# from the repo root, after installing requirements
cd src/vital && python app.py                      # local dev server
cd src/vital && gunicorn -w 1 --threads 8 app:app  # production-style
```

Run the test suite from the repo root: `pytest`.

## Notes

- Configuration is entirely environment-driven; see the repo-root
  `.env.example` for every variable.
- Production secrets belong in the server's environment, never in a
  deployed `.env`.
