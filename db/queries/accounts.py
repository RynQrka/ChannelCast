"""
db/queries/accounts.py

All SQL operations for the accounts table.
"""

from __future__ import annotations

import uuid
from typing import Any

from db.init import get_db


def insert_account(entity_id: str, ig_username: str) -> str:
    """Insert a new account record and return its account_id."""
    account_id = str(uuid.uuid4())
    with get_db() as db:
        db.execute(
            """
            INSERT INTO accounts (account_id, entity_id, ig_username)
            VALUES (?, ?, ?)
            """,
            (account_id, entity_id, ig_username.lower()),
        )
    return account_id


def get_account_by_entity(entity_id: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM accounts WHERE entity_id = ?", (entity_id,)
        ).fetchone()
    return dict(row) if row else None


def get_account_by_username(username: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM accounts WHERE ig_username = ?",
            (username.lower(),),
        ).fetchone()
    return dict(row) if row else None


def get_account(account_id: str) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
    return dict(row) if row else None


def get_all_active_accounts() -> list[dict[str, Any]]:
    """Return accounts whose entity status is 'active'."""
    with get_db() as db:
        rows = db.execute(
            """
            SELECT a.* FROM accounts a
            JOIN entities e ON a.entity_id = e.entity_id
            WHERE e.status = 'active'
            ORDER BY a.created_at
            """,
        ).fetchall()
    return [dict(r) for r in rows]


def update_last_synced(account_id: str, ig_media_id: str) -> None:
    with get_db() as db:
        db.execute(
            """
            UPDATE accounts
               SET last_synced_ig_media_id = ?,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
             WHERE account_id = ?
            """,
            (ig_media_id, account_id),
        )


def increment_total_archived(account_id: str, count: int = 1) -> None:
    with get_db() as db:
        db.execute(
            """
            UPDATE accounts
               SET total_archived = total_archived + ?,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
             WHERE account_id = ?
            """,
            (count, account_id),
        )


def set_bootstrap_complete(account_id: str) -> None:
    with get_db() as db:
        db.execute(
            """
            UPDATE accounts
               SET bootstrap_complete = 1,
                   updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
             WHERE account_id = ?
            """,
            (account_id,),
        )
