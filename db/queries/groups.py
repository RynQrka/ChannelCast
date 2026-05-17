"""
db/queries/groups.py

All SQL operations for the groups table.
"""

from __future__ import annotations

import uuid
from typing import Any

from db.init import get_db


def insert_group(account_count: int) -> str:
    """Create a new group record and return its group_id."""
    group_id = str(uuid.uuid4())
    with get_db() as db:
        db.execute(
            "INSERT INTO groups (group_id, account_count) VALUES (?, ?)",
            (group_id, account_count),
        )
    return group_id


def get_group(group_id: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM groups WHERE group_id = ?", (group_id,)
        ).fetchone()
    return dict(row) if row else None
