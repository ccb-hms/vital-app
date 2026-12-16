"""Single SQLite storage layer for VITAL: lectures, snippets, conversations, chat turns.

One file holds everything (course content, vectors, chat transcripts) so the
deployment has exactly one thing to persist. The file lives OUTSIDE the app
directory (see shared.env.resolve_data_dir) because most hosts replace that
directory on every redeploy.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

from shared.env import is_production, resolve_data_dir

log = logging.getLogger(__name__)

# fts5 keeps a mirror of snippets.text for keyword recall; the triggers keep it
# in sync so ingest/delete code never has to remember to. chat_turns carries a
# denormalized lecture_title so instructor analytics survive content deletion,
# and deliberately has no FK to lectures for the same reason.
SCHEMA = """
CREATE TABLE IF NOT EXISTS lectures (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  module_name TEXT,
  module_index INTEGER,
  session_index INTEGER,
  viewer_url TEXT,
  panopto_session_id TEXT,
  source_type TEXT NOT NULL DEFAULT 'video',
  summary TEXT,
  quiz_times_ms TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS snippets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  lecture_id TEXT NOT NULL,
  start_ms INTEGER,
  end_ms INTEGER,
  text TEXT NOT NULL,
  embedding BLOB,
  embed_model TEXT,
  FOREIGN KEY(lecture_id) REFERENCES lectures(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_snippets_lecture ON snippets(lecture_id);
CREATE INDEX IF NOT EXISTS idx_lectures_source_type ON lectures(source_type);

CREATE VIRTUAL TABLE IF NOT EXISTS snippets_fts USING fts5(
  text, content='snippets', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS snippets_fts_insert AFTER INSERT ON snippets BEGIN
  INSERT INTO snippets_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS snippets_fts_delete AFTER DELETE ON snippets BEGIN
  INSERT INTO snippets_fts(snippets_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

CREATE TRIGGER IF NOT EXISTS snippets_fts_update AFTER UPDATE OF text ON snippets BEGIN
  INSERT INTO snippets_fts(snippets_fts, rowid, text) VALUES ('delete', old.id, old.text);
  INSERT INTO snippets_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  course_id TEXT,
  lecture_id TEXT,
  started_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chat_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL,
  lecture_id TEXT,
  lecture_title TEXT,
  user_id TEXT,
  course_id TEXT,
  paused_seconds REAL,
  request_text TEXT,
  response_text TEXT,
  move TEXT,
  hint_level INTEGER,
  learner_state TEXT,
  is_offtopic INTEGER,
  used_rag INTEGER,
  rag_hit_count INTEGER,
  rag_top_score REAL,
  rag_snippet_ids TEXT,
  rag_context_preview TEXT,
  model TEXT,
  latency_ms INTEGER,
  error TEXT,
  created_at_utc TEXT NOT NULL,
  created_at_local TEXT,
  timezone TEXT,
  FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_turns_conversation ON chat_turns(conversation_id);
CREATE INDEX IF NOT EXISTS idx_turns_lecture ON chat_turns(lecture_id);
CREATE INDEX IF NOT EXISTS idx_turns_created ON chat_turns(created_at_utc);
"""

_CHAT_TURN_COLUMNS = {
    'conversation_id', 'lecture_id', 'lecture_title', 'user_id', 'course_id',
    'paused_seconds', 'request_text', 'response_text', 'move', 'hint_level',
    'learner_state', 'is_offtopic', 'used_rag', 'rag_hit_count', 'rag_top_score',
    'rag_snippet_ids', 'rag_context_preview', 'model', 'latency_ms', 'error',
    'created_at_utc', 'created_at_local', 'timezone',
}


def resolve_db_path() -> str | Path:
    """Resolve the database location.

    VITAL_DB_PATH wins when set and may be a plain path or a sqlite:/file: URI
    (some hosts, Posit Connect among them, hand out storage locations as URIs);
    otherwise the file lives inside the persistent data directory.
    """
    raw = os.environ.get('VITAL_DB_PATH', '')
    if raw:
        if raw.lower().startswith(('sqlite:', 'file:')):
            return raw
        path = Path(raw).expanduser()
        if is_production() and not path.is_absolute():
            # Same trap as a relative VITAL_DATA_DIR: it would resolve against
            # the app directory and die on the next redeploy.
            raise RuntimeError(
                f'VITAL_DB_PATH must be an absolute server path in production, '
                f'got {raw!r}.'
            )
        return path
    return resolve_data_dir() / 'vital.db'


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection with the pragmas every caller needs.

    sqlite: URIs are rewritten to file: because Python's sqlite3 only accepts
    the file: scheme. foreign_keys is per-connection in SQLite (off by
    default) - without it, deleting a lecture orphans its snippets forever.
    journal_mode defaults to WAL; set SQLITE_JOURNAL_MODE=DELETE when the
    database lives on NFS, where WAL's shared-memory file is unsafe.
    """
    if isinstance(db_path, str) and db_path.lower().startswith(('sqlite:', 'file:')):
        uri = 'file:' + db_path[len('sqlite:'):] if db_path.lower().startswith('sqlite:') else db_path
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    else:
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=5000')
    conn.execute(f"PRAGMA journal_mode={os.environ.get('SQLITE_JOURNAL_MODE', 'WAL')}")
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn


def bootstrap(db_path: str | Path) -> None:
    """Create the database and schema if missing; add late columns. Idempotent."""
    if isinstance(db_path, Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        # CREATE IF NOT EXISTS skips existing tables, so columns added after
        # a deployment's first boot need explicit migration.
        _ensure_column(conn, table='lectures', column='quiz_times_ms', decl='TEXT')
        _ensure_column(conn, table='chat_turns', column='learner_state', decl='TEXT')
        conn.commit()
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, *, table: str, column: str, decl: str) -> None:
    existing = {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
    if column not in existing:
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
        log.info(f'Migrated {table}: added column {column}')


# ── vectors ────────────────────────────────────────────────────────────────

def pack_vector(vector: list[float]) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def unpack_vector(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


# ── lectures / snippets ────────────────────────────────────────────────────

def list_lectures(conn: sqlite3.Connection, source_type: str | None = None) -> list[sqlite3.Row]:
    query = 'SELECT * FROM lectures'
    params: tuple = ()
    if source_type:
        query += ' WHERE source_type = ?'
        params = (source_type,)
    query += ' ORDER BY module_index, session_index, title'
    return conn.execute(query, params).fetchall()


def get_lecture(conn: sqlite3.Connection, lecture_id: str) -> sqlite3.Row | None:
    return conn.execute('SELECT * FROM lectures WHERE id = ?', (lecture_id,)).fetchone()


def find_lecture_by_title(conn: sqlite3.Connection, title: str) -> sqlite3.Row | None:
    return conn.execute('SELECT * FROM lectures WHERE title = ?', (title,)).fetchone()


def insert_lecture_with_snippets(
    conn: sqlite3.Connection,
    *,
    lecture_id: str,
    title: str,
    module_name: str | None,
    module_index: int | None,
    session_index: int | None,
    viewer_url: str | None,
    panopto_session_id: str | None,
    source_type: str,
    snippets: list[dict],
    vectors: list[list[float]],
    embed_model: str | None,
    summary: str | None = None,
    quiz_times_ms: list[int] | None = None,
) -> int:
    """Insert a lecture and all its snippets in one transaction.

    Atomic on purpose: committing the lecture row before its snippets would
    let an embedding failure leave a phantom lecture with zero snippets. Raises ValueError on a snippet/vector count mismatch rather
    than silently zip-truncating.
    """
    if len(snippets) != len(vectors):
        raise ValueError(
            f'{len(snippets)} snippets but {len(vectors)} vectors - embedding batch '
            'came back incomplete; refusing to index a partial lecture.'
        )
    with conn:
        conn.execute(
            'INSERT INTO lectures (id, title, module_name, module_index, session_index,'
            ' viewer_url, panopto_session_id, source_type, summary, quiz_times_ms)'
            ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (lecture_id, title, module_name, module_index, session_index,
             viewer_url, panopto_session_id, source_type, summary,
             json.dumps(quiz_times_ms) if quiz_times_ms else None),
        )
        for snippet, vector in zip(snippets, vectors):
            conn.execute(
                'INSERT INTO snippets (lecture_id, start_ms, end_ms, text, embedding, embed_model)'
                ' VALUES (?, ?, ?, ?, ?, ?)',
                (lecture_id, snippet.get('start_ms'), snippet.get('end_ms'),
                 snippet['text'], pack_vector(vector), embed_model),
            )
    return len(snippets)


def delete_lecture(conn: sqlite3.Connection, lecture_id: str) -> None:
    # snippets + fts rows go with it via FK cascade + triggers.
    with conn:
        conn.execute('DELETE FROM lectures WHERE id = ?', (lecture_id,))


def set_lecture_summary(conn: sqlite3.Connection, lecture_id: str, summary: str) -> None:
    with conn:
        conn.execute('UPDATE lectures SET summary = ? WHERE id = ?', (summary, lecture_id))


def snippet_count(conn: sqlite3.Connection, lecture_id: str) -> int:
    row = conn.execute(
        'SELECT COUNT(*) AS n FROM snippets WHERE lecture_id = ?', (lecture_id,)
    ).fetchone()
    return int(row['n'])


def _filesystem_path(db_path: str | Path) -> Path | None:
    """Best-effort translation of a db location to a filesystem path.

    URI forms vary (file:, sqlite:, doubled slashes), so this degrades to
    None rather than guessing wrong - callers show 'n/a' for size.
    """
    if isinstance(db_path, Path):
        return db_path
    lowered = db_path.lower()
    for prefix in ('sqlite:', 'file:'):
        if lowered.startswith(prefix):
            candidate = db_path[len(prefix):].lstrip('/')
            return Path('/' + candidate)
    return Path(db_path)


def db_health(db_path: str | Path) -> dict:
    """Snapshot for the admin health card: sizes, counts, journal mode."""
    conn = connect(db_path)
    try:
        counts = {
            table: conn.execute(f'SELECT COUNT(*) AS n FROM {table}').fetchone()['n']
            for table in ('lectures', 'snippets', 'conversations', 'chat_turns')
        }
        journal_mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
    finally:
        conn.close()
    size_bytes = None
    fs_path = _filesystem_path(db_path)
    if fs_path is not None and fs_path.exists():
        size_bytes = fs_path.stat().st_size
    return {
        'db_path': str(db_path),
        'size_bytes': size_bytes,
        'journal_mode': journal_mode,
        **{f'{table}_count': n for table, n in counts.items()},
    }


# ── conversations / chat turns ─────────────────────────────────────────────

def distinct_lecture_titles(
    conn: sqlite3.Connection, *, since_utc: str, until_utc: str
) -> list[str | None]:
    """Lecture titles with chat activity in the window; None when null-titled rows exist."""
    rows = conn.execute(
        'SELECT DISTINCT lecture_title FROM chat_turns'
        ' WHERE created_at_utc >= ? AND created_at_utc <= ?',
        (since_utc, until_utc),
    ).fetchall()
    titles = sorted({r['lecture_title'] for r in rows if r['lecture_title'] is not None})
    if any(r['lecture_title'] is None for r in rows):
        titles.append(None)
    return titles


def get_chat_turns(
    conn: sqlite3.Connection,
    *,
    since_utc: str,
    until_utc: str,
    lecture_title: str | None,
) -> list[dict]:
    """Chat turns for one lecture in a UTC window, oldest first.

    lecture_title=None deliberately means 'rows with NO lecture context'
    (IS NULL), matching the insights UI's unassigned bucket - it is not an
    unfiltered query.
    """
    query = (
        'SELECT * FROM chat_turns WHERE created_at_utc >= ? AND created_at_utc <= ?'
    )
    params: list = [since_utc, until_utc]
    if lecture_title is None:
        query += ' AND lecture_title IS NULL'
    else:
        query += ' AND lecture_title = ?'
        params.append(lecture_title)
    query += ' ORDER BY created_at_utc'
    return [dict(r) for r in conn.execute(query, params).fetchall()]


def create_conversation(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    course_id: str | None,
    lecture_id: str | None,
) -> str:
    conversation_id = uuid.uuid4().hex
    with conn:
        conn.execute(
            'INSERT INTO conversations (id, user_id, course_id, lecture_id) VALUES (?, ?, ?, ?)',
            (conversation_id, user_id, course_id, lecture_id),
        )
    return conversation_id


def insert_chat_turn(conn: sqlite3.Connection, fields: dict) -> None:
    """Persist one chat turn, stamping timestamps.

    Unknown keys are dropped (with a debug log) rather than raising so the
    tutor can evolve its metadata without breaking logging mid-semester.
    """
    row = {k: v for k, v in fields.items() if k in _CHAT_TURN_COLUMNS}
    dropped = set(fields) - set(row)
    if dropped:
        log.debug(f'insert_chat_turn dropped unknown fields: {sorted(dropped)}')
    now_utc = datetime.now(timezone.utc)
    row.setdefault('created_at_utc', now_utc.isoformat())
    tz_name = os.environ.get('VITAL_TIMEZONE', 'America/New_York')
    try:
        row.setdefault('created_at_local', now_utc.astimezone(ZoneInfo(tz_name)).isoformat())
        row.setdefault('timezone', tz_name)
    except ZoneInfoNotFoundError:
        # Host without a tz database: UTC-only rows beat a dead logging path.
        log.warning(f'Timezone {tz_name!r} unavailable; logging local time as UTC')
        row.setdefault('created_at_local', now_utc.isoformat())
        row.setdefault('timezone', 'UTC')
    if isinstance(row.get('rag_snippet_ids'), (list, tuple)):
        row['rag_snippet_ids'] = json.dumps(list(row['rag_snippet_ids']))
    columns = ', '.join(row)
    placeholders = ', '.join('?' for _ in row)
    with conn:
        conn.execute(
            f'INSERT INTO chat_turns ({columns}) VALUES ({placeholders})',
            tuple(row.values()),
        )
