"""Panopto URL helpers."""

from __future__ import annotations

import re

_SESSION_ID = re.compile(
    r'[?&]id=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})',
    re.IGNORECASE,
)


def extract_panopto_session_id(viewer_url: str | None) -> str | None:
    """Pull the session GUID out of a Panopto viewer URL, or None.

    Matches the id= query parameter of Viewer.aspx-style URLs. Used both at
    ingest (to store the GUID for embedding) and by the watch route (to
    recover a GUID for lectures saved with only a viewer URL).
    """
    if not viewer_url:
        return None
    match = _SESSION_ID.search(viewer_url)
    return match.group(1) if match else None
