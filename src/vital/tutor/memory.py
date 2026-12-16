"""Per-conversation memory: verbatim recent turns + a compressed overflow summary."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from shared import llm

log = logging.getLogger(__name__)

# 24 turns = 12 exchanges verbatim before anything is compressed, and clips
# long enough that the tutor's own explanations survive intact - a shorter
# window (say 10 turns of 300 chars) makes the bot forget its own answers
# within a few questions. Worst case ~17k chars of history per prompt: cheap for the
# models in use, and the overflow summary bounds growth beyond the window.
MAX_TURNS = int(os.environ.get('TUTOR_MEMORY_TURNS', '24'))
TURN_CLIP_CHARS = int(os.environ.get('TUTOR_MEMORY_TURN_CHARS', '700'))
SUMMARY_WORD_BUDGET = 200


@dataclass
class ConversationMemory:
    """Rolling window of recent turns; older turns fold into a text summary.

    Compression asks the model for plain prose and stores it as inert text;
    model output is never evaluated as code. Degrades by dropping oldest turns unsummarized
    when the compression call fails.
    """

    max_turns: int = MAX_TURNS
    turns: list[dict] = field(default_factory=list)
    overflow_summary: str = ''

    def add_turn(self, role: str, text: str) -> None:
        self.turns.append({'role': role, 'text': (text or '')[:TURN_CLIP_CHARS]})
        if len(self.turns) > self.max_turns:
            self._compress_overflow()

    def _compress_overflow(self) -> None:
        overflow = self.turns[:-self.max_turns]
        self.turns = self.turns[-self.max_turns:]
        transcript = '\n'.join(f"{t['role']}: {t['text']}" for t in overflow)
        messages = [
            {
                'role': 'system',
                'content': (
                    'Merge the running summary and the new turns into one plain-text '
                    f'summary of at most {SUMMARY_WORD_BUDGET} words. Keep concepts '
                    'discussed, questions asked, definitions or answers the tutor gave, '
                    'and where the student struggled. Reply with the summary only.'
                ),
            },
            {
                'role': 'user',
                'content': f'Running summary:\n{self.overflow_summary or "(none)"}\n\nNew turns:\n{transcript}',
            },
        ]
        try:
            self.overflow_summary = llm.chat_text(messages).strip()
        except llm.LLMError as e:
            log.warning(f'Memory compression failed; dropping {len(overflow)} turns unsummarized: {e}')

    def as_messages(self) -> list[dict]:
        """Render memory as real chat messages.

        The tutor sends these as genuine user/assistant turns rather than
        flattening them into the system prompt, so the model sees its own
        earlier questions as its own speech and can tell it has already asked
        something. The overflow summary is not included; the caller puts that
        in the system block.
        """
        roles = {'student': 'user', 'tutor': 'assistant'}
        return [
            {'role': roles.get(turn['role'], 'user'), 'content': turn['text']}
            for turn in self.turns
            if turn['text']
        ]

    def context_lines(self) -> str:
        """Render memory for the prompt: summary first, then recent turns."""
        parts = []
        if self.overflow_summary:
            parts.append(f'Earlier in this conversation (summary): {self.overflow_summary}')
        for turn in self.turns:
            parts.append(f"{turn['role']}: {turn['text']}")
        return '\n'.join(parts) if parts else '(no prior conversation)'
