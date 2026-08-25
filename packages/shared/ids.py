"""Prefixed, sortable identifiers.

Prefixes make IDs self-describing in logs and audit records, which matters for
AR-NFR1 (every agent action attributable).
"""

from __future__ import annotations

import time
import uuid


def new_id(prefix: str) -> str:
    """Return a k-sortable id, e.g. ``prof_0000018f2a1c_9f3b...``.

    The millisecond timestamp prefix keeps IDs roughly ordered by creation so
    index locality holds up on high-volume tables (events, messages).
    """
    millis = int(time.time() * 1000)
    return f"{prefix}_{millis:012x}{uuid.uuid4().hex[:16]}"
