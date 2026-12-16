"""Transcript and document ingestion: parse, chunk, embed, summarize, store.

One cue scanner handles both WebVTT and SRT (they differ only in decoration
around identical `start --> end` lines), so there is no format-sniffing to
misroute a short-form VTT file and silently lose most of its cues.
"""

from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path

import storage
from shared import llm

log = logging.getLogger(__name__)

# Hours are optional: Panopto exports short-form (mm:ss.mmm) captions for
# videos under an hour, and both separators appear in the wild.
_TIMESTAMP = re.compile(r'(?:(?P<h>\d{1,2}):)?(?P<m>\d{1,2}):(?P<s>\d{2})[.,](?P<ms>\d{3})')
_TIME_LINE = re.compile(
    r'(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{3}'
)

SNIPPET_MAX_CHARS = 400
CUE_MERGE_MAX_GAP_MS = 1500
SUMMARY_MAX_INPUT_CHARS = 24_000


def _to_ms(match: re.Match) -> int:
    hours = int(match['h'] or 0)
    return ((hours * 3600 + int(match['m']) * 60 + int(match['s'])) * 1000 + int(match['ms']))


_CLOCK = re.compile(r'^(?:(\d{1,2}):)?(\d{1,3}):(\d{2})$|^(\d+)$')


def parse_clock_times(raw: str) -> list[int]:
    """Parse instructor-entered timestamps ('12:30, 1:02:03, 45') into ms.

    Accepts mm:ss, h:mm:ss, or bare seconds, comma/whitespace separated.
    Used for in-video quiz anchors entered on the add-video form.

    Raises:
        ValueError: naming the offending entry, so the form can echo it back.
    """
    times: list[int] = []
    for entry in re.split(r'[,\s]+', raw.strip()):
        if not entry:
            continue
        match = _CLOCK.match(entry)
        if not match:
            raise ValueError(
                f'Could not read time {entry!r} - use mm:ss or h:mm:ss (e.g. 12:30, 1:02:03).'
            )
        if match.group(4) is not None:
            times.append(int(match.group(4)) * 1000)
            continue
        hours = int(match.group(1) or 0)
        minutes, seconds = int(match.group(2)), int(match.group(3))
        if seconds >= 60:
            raise ValueError(f'Could not read time {entry!r} - seconds must be 00-59.')
        times.append((hours * 3600 + minutes * 60 + seconds) * 1000)
    return sorted(times)


def parse_timed_transcript(text: str) -> list[dict]:
    """Parse VTT or SRT content into cue dicts; [] when no timecodes exist.

    Scans for time lines and collects the following lines as cue text until a
    blank line or the next time line. SRT index lines and VTT headers/settings
    never match a time line, so they are skipped without format detection.
    """
    cues: list[dict] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not _TIME_LINE.match(line):
            i += 1
            continue
        start_raw, _, end_raw = line.partition('-->')
        m_start = _TIMESTAMP.search(start_raw)
        m_end = _TIMESTAMP.search(end_raw)
        i += 1
        if not (m_start and m_end):
            continue
        buf = []
        while i < len(lines) and lines[i].strip() and not _TIME_LINE.match(lines[i].strip()):
            if lines[i].strip().upper() != 'WEBVTT':
                buf.append(lines[i].strip())
            i += 1
        cue_text = ' '.join(buf).strip()
        if cue_text:
            cues.append({'start_ms': _to_ms(m_start), 'end_ms': _to_ms(m_end), 'text': cue_text})
    return cues


def merge_small_cues(
    cues: list[dict],
    max_chars: int = SNIPPET_MAX_CHARS,
    max_gap_ms: int = CUE_MERGE_MAX_GAP_MS,
) -> list[dict]:
    """Merge adjacent short cues into ~sentence-sized snippets."""
    if not cues:
        return []
    merged: list[dict] = []
    cur = dict(cues[0])
    for cue in cues[1:]:
        gap = cue['start_ms'] - cur['end_ms']
        if len(cur['text']) < max_chars and gap <= max_gap_ms:
            cur['text'] = f"{cur['text']} {cue['text']}".strip()
            cur['end_ms'] = cue['end_ms']
        else:
            merged.append(cur)
            cur = dict(cue)
    merged.append(cur)
    return merged


def chunk_text(text: str, chunk_size: int = SNIPPET_MAX_CHARS) -> list[dict]:
    """Pack sentences into ~chunk_size character snippets with one-sentence overlap.

    Untimed sources (PDF/DOCX/plain text) get start_ms=end_ms=None. The
    overlap keeps a thought that straddles a boundary retrievable from either
    chunk; it is skipped when the carried sentence alone would dominate the
    next chunk.
    """
    sentences = [s.strip() for s in re.split(r'(?<=[.?!])\s+', text.strip()) if s.strip()]
    snippets: list[dict] = []
    buf: list[str] = []
    size = 0
    for sentence in sentences:
        if size + len(sentence) + 1 > chunk_size and buf:
            snippets.append({'start_ms': None, 'end_ms': None, 'text': ' '.join(buf)})
            carry = buf[-1] if len(buf[-1]) < chunk_size // 2 else None
            buf = [carry] if carry else []
            size = len(carry) + 1 if carry else 0
        buf.append(sentence)
        size += len(sentence) + 1
    if buf:
        snippets.append({'start_ms': None, 'end_ms': None, 'text': ' '.join(buf)})
    return snippets


def extract_text_from_pdf(pdf_path: Path) -> str:
    try:
        import pdfplumber
    except ImportError as e:
        raise ImportError('pdfplumber is required for PDF ingestion: pip install pdfplumber') from e
    parts = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                parts.append(page_text)
    return '\n\n'.join(parts)


def extract_text_from_docx(docx_path: Path) -> str:
    try:
        from docx import Document
    except ImportError as e:
        raise ImportError('python-docx is required for DOCX ingestion: pip install python-docx') from e
    doc = Document(str(docx_path))
    return '\n\n'.join(p.text for p in doc.paragraphs if p.text.strip())


def extract_snippets(file_path: Path) -> list[dict]:
    """Turn any supported file into snippet dicts (timed when timecodes exist)."""
    suffix = file_path.suffix.lower()
    if suffix == '.pdf':
        return chunk_text(extract_text_from_pdf(file_path))
    if suffix == '.docx':
        return chunk_text(extract_text_from_docx(file_path))
    content = file_path.read_text(encoding='utf-8', errors='ignore')
    cues = parse_timed_transcript(content)
    if cues:
        return merge_small_cues(cues)
    return chunk_text(content)


def summarize_lecture(title: str, snippets: list[dict]) -> str | None:
    """Generate the lecture summary once, at ingest.

    The tutor injects this into every turn's prompt; generating it here
    (instead of per chat turn, as before) removes a full-transcript LLM call
    from the student's latency path. Degrades to None - a lecture without a
    summary is still fully usable.
    """
    text = ' '.join(s['text'] for s in snippets)[:SUMMARY_MAX_INPUT_CHARS]
    messages = [
        {
            'role': 'system',
            'content': (
                'You summarize lecture material for a tutoring assistant. Write a factual '
                'summary of at most 200 words covering the main concepts in order. No preamble.'
            ),
        },
        {'role': 'user', 'content': f'Lecture title: {title}\n\nTranscript:\n{text}'},
    ]
    try:
        return llm.chat_text(messages)
    except llm.LLMError as e:
        log.warning(f'Lecture summary generation failed for {title!r}: {e}')
        return None


def ingest_source(
    db_path: str | Path,
    *,
    title: str,
    file_path: Path,
    module_name: str | None = None,
    module_index: int | None = None,
    session_index: int | None = None,
    viewer_url: str | None = None,
    panopto_session_id: str | None = None,
    source_type: str = 'video',
    lecture_id: str | None = None,
    summarize: bool = True,
    quiz_times_ms: list[int] | None = None,
) -> tuple[str, int]:
    """Parse, embed, summarize, and store one source atomically.

    Returns:
        (lecture_id, snippet_count)

    Raises:
        ValueError: when the file yields no usable text.
        llm.LLMError: when embedding fails (nothing is written in that case).
    """
    snippets = extract_snippets(file_path)
    if not snippets:
        raise ValueError(
            f'No usable text extracted from {file_path.name}. For transcripts, check the '
            'file contains cue text; for PDFs, check it is not a pure image scan.'
        )
    vectors = llm.embed_texts([s['text'] for s in snippets])
    summary = summarize_lecture(title, snippets) if summarize else None
    lecture_id = lecture_id or uuid.uuid4().hex
    conn = storage.connect(db_path)
    try:
        count = storage.insert_lecture_with_snippets(
            conn,
            lecture_id=lecture_id,
            title=title,
            module_name=module_name,
            module_index=module_index,
            session_index=session_index,
            viewer_url=viewer_url,
            panopto_session_id=panopto_session_id,
            source_type=source_type,
            snippets=snippets,
            vectors=vectors,
            embed_model=llm.embed_model_name(),
            summary=summary,
            quiz_times_ms=quiz_times_ms,
        )
    finally:
        conn.close()
    log.info(f'Ingested {title!r}: {count} snippets ({source_type})')
    return lecture_id, count
