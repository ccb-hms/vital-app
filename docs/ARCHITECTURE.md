# Architecture

How VITAL is structured as a software system.

## System overview

One Flask application serving two experiences from one deployment:

- **Instructor** (direct app URL → `/admin/`): register Panopto
  lectures with transcripts, upload documents, delete/replace content, read
  engagement insights, check database health.
- **Student** (Canvas LTI launch → `/dashboard`): browse lectures by module,
  watch in an embedded Panopto player, and chat with the tutor while paused.

The root route sends LTI-launched sessions to the student dashboard and
everyone else to the admin dashboard.

## Modules

| Module | Responsibility |
|---|---|
| `app.py` | Flask assembly: env, secret key, cookie policy, ProxyFix, DB bootstrap, CSRF token plumbing, CSP for the Canvas iframe |
| `storage.py` | The single SQLite layer: schema, per-connection pragmas, all queries |
| `ingest.py` | Parsing (VTT/SRT/timed-txt/PDF/DOCX), cue merging, sentence chunking with overlap, embedding, ingest-time lecture summaries |
| `retrieval.py` | Cached corpus (numpy matrix) + hybrid search + temporal bucketing |
| `tutor/` | The agentic tutor: `engine.py` (tool-calling loop, move taxonomy), `conversations.py` (per-(user, lecture) state store), `memory.py` (rolling window + compressed summary) |
| `analytics.py` | Pure functions over chat_turns rows: stats, LLM summary, anonymized labelling |
| `admin_routes.py` / `viewer_routes.py` / `lti_routes.py` | The three blueprints |
| `shared/` | `env.py` (env parsing, data dir, secret key), `llm.py` (lazy OpenAI/Azure client, raises `LLMError`), `security.py` (CSRF), `panopto.py` (URL → GUID) |

## Data model (one SQLite file)

`$VITAL_DATA_DIR/vital.db`, WAL journal, `foreign_keys=ON` per connection:

- **lectures** — id, title, module/lecture ordering, viewer_url,
  panopto_session_id, source_type (video|document), ingest-time `summary`.
- **snippets** — lecture FK (CASCADE), start/end ms (NULL for documents),
  text, float32 `embedding` blob, `embed_model` stamp (rows embedded with a
  different model than the current one are excluded from retrieval, loudly).
- **snippets_fts** — FTS5 mirror of snippet text, trigger-synced.
- **conversations** — one row per (student, lecture) chat thread.
- **chat_turns** — the durable transcript: request/response, pedagogical
  `move`, `hint_level`, retrieval metadata, model, latency, error, and a
  denormalized `lecture_title` so analytics survive content deletion.

The schema bootstraps automatically on first boot.

## A chat turn, end to end

1. `player.html` boots `ChatApp` (`static/app.js`). Chat is enabled exactly
   when the video is not playing; pausing is what opens the conversation.
2. `POST /chat` `{message, lecture_id, t_seconds}` with a CSRF header.
3. The route resolves identity (LTI `user_id`, else a stable anonymous
   browser id), fetches the `(user, lecture)` conversation from the
   in-process store (TTL + LRU bounded, per-conversation lock), and calls
   `TutorEngine.respond`.
4. The engine builds one system prompt: teaching constitution + the 8-move
   guide + lecture title/summary + playhead position + conversation memory.
   The model either answers directly or calls `search_course_content`; tool
   rounds are capped at 2, then an answer is forced. Typical turn = 1-3 LLM
   calls, no per-turn transcript summarization (summaries are made at
   ingest).
5. The reply is structured `(move, text)`. Scaffolding moves walk a 0-3 hint
   ladder stored on the conversation; terminal moves reset it.
6. The turn is logged to `chat_turns` (including failures: LLM errors return
   a friendly retry message and log the real error).

## Retrieval

- Corpus cached per process as a normalized float32 matrix; staleness is
  detected via `PRAGMA data_version`, so content ingested in one worker
  process is visible to chats in all workers without a restart.
- Score = cosine similarity + FTS5 bm25 keyword boost + temporal bonus.
- Temporal buckets relative to the student's playhead: `past` (small bonus),
  `near` (±45 s), `future` (small penalty — the tutor previews rather than
  spoils), `unknown` (documents and unordered lectures; no bias).
- All knobs are env-tunable (`RETRIEVAL_*` in `.env.example`).

## Tutoring model

The pedagogy is an 8-move taxonomy (socratic_probe,
hint, prompt, explanation, feedback, redirect, future_content_notice,
direct_answer) with its evidence-based rationale — see
`docs/EDUCATIONAL_MODEL.md`. The control flow is agentic: the model judges
which move fits and whether it needs course evidence, with no separate
router pass and no unconditional retrieval.

## Authentication model

- **Admin**: password login (`ADMIN_PASSWORD`; unset = disabled), or on
  Posit Connect only, trust of Connect's authenticated-user header (opt-in
  via `TRUST_POSIT_CONNECT_AUTH`). All POSTs CSRF-checked.
- **Student**: LTI 1.3 launch establishes the session; failed validation is
  rejected with 403. `/chat` auth is staged via `CHAT_AUTH_MODE`
  (off → log → enforce).
- Cookies are `SameSite=None; Secure` (required inside the Canvas iframe),
  which is exactly why CSRF tokens are mandatory app-wide.

## Panopto embedding and the auth fallback

The player uses the official Panopto Embed API inside the Canvas iframe —
a nested third-party context where Panopto's sign-in cannot always complete.
`onIframeReady` fires only after embedded auth succeeds; if it hasn't fired
within 8 seconds, the page shows an "open this lecture in Panopto" banner
(top-level tab establishes the Panopto session) with a reload button. The
watch route recovers a missing Panopto GUID from the viewer URL and vice
versa, so lectures registered with either identifier remain playable.
