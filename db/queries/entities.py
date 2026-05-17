"""
db/queries/entities.py

All SQL operations for the entities table.
"""

from __future__ import annotations

import uuid
from typing import Any

from db.init import get_db


def insert_entity(
    group_id: str,
    ig_username: str,
    ig_username_clean: str,
    telegram_channel_id: str,
    telegram_channel_name: str,
) -> str:
    """Insert a new entity and return its entity_id."""
    entity_id = str(uuid.uuid4())
    with get_db() as db:
        db.execute(
            """
            INSERT INTO entities
                (entity_id, group_id, ig_username, ig_username_clean,
                 telegram_channel_id, telegram_channel_name, status)
            VALUES (?, ?, ?, ?, ?, ?, 'active')
            """,
            (
                entity_id,
                group_id,
                ig_username.lower(),
                ig_username_clean,
                str(telegram_channel_id),
                telegram_channel_name,
            ),
        )
    return entity_id


def get_entity_by_username(username: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM entities WHERE ig_username = ?",
            (username.lower(),),
        ).fetchone()
    return dict(row) if row else None


def get_entity(entity_id: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM entities WHERE entity_id = ?", (entity_id,)
        ).fetchone()
    return dict(row) if row else None


def get_all_entities(status: str | None = None) -> list[dict[str, Any]]:
    with get_db() as db:
        if status:
            rows = db.execute(
                "SELECT * FROM entities WHERE status = ? ORDER BY created_at",
                (status,),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM entities ORDER BY created_at"
            ).fetchall()
    return [dict(r) for r in rows]


def update_entity_status(entity_id: str, status: str) -> None:
    with get_db() as db:
        db.execute(
            """
            UPDATE entities SET status = ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE entity_id = ?
            """,
            (status, entity_id),
        )


def update_entity_channel(entity_id: str, channel_id: str, channel_name: str) -> None:
    with get_db() as db:
        db.execute(
            """
            UPDATE entities
               SET telegram_channel_id   = ?,
                   telegram_channel_name = ?,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
             WHERE entity_id = ?
            """,
            (channel_id, channel_name, entity_id),
        )
