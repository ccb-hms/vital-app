"""In-process conversation state, keyed by (user, lecture), with TTL + LRU bounds.

Each student gets their own memory per lecture, with a per-conversation lock
so concurrent requests cannot race on shared state. This store is
per-process: with several worker processes a student re-routed to another
worker gets a fresh memory, which degrades
politely - the durable transcript always lives in the chat_turns table, and
this store is the seam where a DB-backed memory can slot in later.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from .memory import ConversationMemory

TTL_SECONDS = 7200
MAX_CONVERSATIONS = 300


@dataclass
class Conversation:
    """Everything the tutor remembers about one (user, lecture) thread."""

    id: str
    memory: ConversationMemory = field(default_factory=ConversationMemory)
    progression_step: int = 0
    # Last move played, so allowed_moves() can stop a deflection repeating.
    last_move: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_used: float = field(default_factory=time.monotonic)


class ConversationStore:
    def __init__(self, ttl_seconds: float = TTL_SECONDS, max_size: int = MAX_CONVERSATIONS):
        self._ttl = ttl_seconds
        self._max_size = max_size
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str], Conversation] = OrderedDict()

    def get_or_create(self, key: tuple[str, str], conversation_id_factory) -> Conversation:
        """Fetch the live conversation for key, or start one.

        conversation_id_factory is called only on creation (it persists the
        conversations row and returns its id), so a DB write happens once per
        conversation, not once per turn.
        """
        now = time.monotonic()
        with self._lock:
            expired = [k for k, c in self._items.items() if now - c.last_used > self._ttl]
            for stale_key in expired:
                del self._items[stale_key]
            conversation = self._items.get(key)
            if conversation is None:
                conversation = Conversation(id=conversation_id_factory())
                self._items[key] = conversation
            conversation.last_used = now
            # Size cap runs after insertion; the fresh key just moved to the
            # end, so popitem(last=False) can never evict it.
            self._items.move_to_end(key)
            while len(self._items) > self._max_size:
                self._items.popitem(last=False)
            return conversation

    def __len__(self) -> int:
        return len(self._items)


# Process-wide store used by the viewer blueprint.
store = ConversationStore()
