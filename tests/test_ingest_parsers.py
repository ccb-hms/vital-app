"""Table tests for the ingest parsers and chunkers (pure functions)."""

from __future__ import annotations

import pytest

from ingest import chunk_text, merge_small_cues, parse_clock_times, parse_timed_transcript

SRT_STANDARD = """1
00:00:01,000 --> 00:00:02,500
Hello there.

2
00:00:03,000 --> 00:00:04,000
Second cue line one
continues on line two

3
00:00:05,000 --> 00:00:06,000
Third cue.
"""

VTT_STANDARD = """WEBVTT

00:00:01.000 --> 00:00:02.500
Hello there.

00:00:03.000 --> 00:00:04.000
Second cue.
"""

VTT_SHORT_FORM = """WEBVTT

00:01.000 --> 00:03.000
Short-form cue.

01:30.500 --> 01:33.000
Second short cue.
"""

VTT_WITH_SETTINGS = """WEBVTT

cue-1
00:00:01.000 --> 00:00:02.000 align:start position:0%
Settings after the timestamp.
"""


def test_srt_all_cues_survive_parsing():
    # A standard 3-cue file parses as three correctly timed cues, with no
    # timestamp lines leaking into the text.
    cues = parse_timed_transcript(SRT_STANDARD)
    assert [(c['start_ms'], c['end_ms']) for c in cues] == [
        (1000, 2500), (3000, 4000), (5000, 6000),
    ]
    assert cues[1]['text'] == 'Second cue line one continues on line two'
    assert '-->' not in cues[0]['text']


def test_srt_crlf_line_endings():
    cues = parse_timed_transcript(SRT_STANDARD.replace('\n', '\r\n'))
    assert len(cues) == 3


def test_srt_without_index_lines():
    no_index = '\n\n'.join(
        block.split('\n', 1)[1] for block in SRT_STANDARD.strip().split('\n\n')
    )
    cues = parse_timed_transcript(no_index)
    assert len(cues) == 3


def test_vtt_standard():
    cues = parse_timed_transcript(VTT_STANDARD)
    assert [(c['start_ms'], c['end_ms'], c['text']) for c in cues] == [
        (1000, 2500, 'Hello there.'),
        (3000, 4000, 'Second cue.'),
    ]


def test_vtt_short_form_timecodes_are_timed():
    # Short-form mm:ss.mmm cues parse like hh:mm:ss ones, so the file is not
    # mistaken for plain text and its timestamps are kept.
    cues = parse_timed_transcript(VTT_SHORT_FORM)
    assert [(c['start_ms'], c['end_ms']) for c in cues] == [
        (1000, 3000), (90500, 93000),
    ]


def test_vtt_cue_settings_after_timestamp():
    cues = parse_timed_transcript(VTT_WITH_SETTINGS)
    assert cues == [
        {'start_ms': 1000, 'end_ms': 2000, 'text': 'Settings after the timestamp.'}
    ]


def test_plain_text_yields_no_cues():
    assert parse_timed_transcript('Just prose.\nNo timecodes at all.') == []


def test_empty_input_yields_no_cues():
    assert parse_timed_transcript('') == []


@pytest.mark.parametrize(
    ('cues', 'expected_count'),
    [
        # Short adjacent cues merge into one snippet.
        ([{'start_ms': 0, 'end_ms': 1000, 'text': 'a'},
          {'start_ms': 1200, 'end_ms': 2000, 'text': 'b'}], 1),
        # A gap over max_gap_ms splits.
        ([{'start_ms': 0, 'end_ms': 1000, 'text': 'a'},
          {'start_ms': 9000, 'end_ms': 9500, 'text': 'b'}], 2),
        # A cue already at max_chars is not extended.
        ([{'start_ms': 0, 'end_ms': 1000, 'text': 'x' * 400},
          {'start_ms': 1100, 'end_ms': 2000, 'text': 'b'}], 2),
        ([], 0),
    ],
)
def test_merge_small_cues(cues, expected_count):
    merged = merge_small_cues(cues)
    assert len(merged) == expected_count
    if merged:
        assert merged[0]['start_ms'] == cues[0]['start_ms']
        assert merged[-1]['end_ms'] == cues[-1]['end_ms']


def test_chunk_text_empty():
    assert chunk_text('') == []


def test_chunk_text_short_single_chunk():
    chunks = chunk_text('One sentence. Two sentences.')
    assert len(chunks) == 1
    assert chunks[0]['start_ms'] is None


def test_chunk_text_overlap_carries_last_sentence():
    sentences = ' '.join(f'Sentence number {i} has a bit of length to it.' for i in range(20))
    chunks = chunk_text(sentences, chunk_size=200)
    assert len(chunks) > 1
    for prev, cur in zip(chunks, chunks[1:]):
        last_sentence = prev['text'].rsplit('.', 2)[-2].strip() + '.'
        assert cur['text'].startswith(last_sentence)


@pytest.mark.parametrize(
    ('raw', 'expected_ms'),
    [
        ('12:30', [750_000]),
        ('1:02:03', [3_723_000]),
        ('45', [45_000]),
        ('12:30, 25:10', [750_000, 1_510_000]),
        ('25:10  12:30', [750_000, 1_510_000]),  # any separator, output sorted
        ('', []),
        ('  ,  ', []),
    ],
)
def test_parse_clock_times(raw, expected_ms):
    assert parse_clock_times(raw) == expected_ms


@pytest.mark.parametrize('raw', ['abc', '12:99', '1:2:3:4', '12:30, oops'])
def test_parse_clock_times_rejects_garbage(raw):
    with pytest.raises(ValueError, match='Could not read time'):
        parse_clock_times(raw)


def test_chunk_text_untimed_document_yields_many_chunks():
    # Documents must produce multiple retrievable chunks.
    text = ' '.join(f'Fact {i} about the course material.' for i in range(60))
    chunks = chunk_text(text, chunk_size=150)
    assert len(chunks) >= 5
