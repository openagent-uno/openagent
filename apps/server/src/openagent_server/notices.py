"""In-app notices: what one person must be told although nobody was watching.

A notice is stored until its recipient dismisses it, so it also reaches someone
whose app was closed when it was raised. It is private to its recipient.
"""
from __future__ import annotations

import time

import aiosqlite

from openagent_core.contracts import canonical_json

_KEPT_PER_RECIPIENT = 50


def _recipient(tenant_id: str, handle: str) -> str:
    return canonical_json([tenant_id, handle])


class NativeNotices:
    def __init__(self, db_path):
        self.db_path = db_path

    async def start(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("""CREATE TABLE IF NOT EXISTS standalone_notices (
                id TEXT PRIMARY KEY, recipient TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
                kind TEXT NOT NULL, definition_id TEXT NOT NULL, run_id TEXT NOT NULL,
                created_at REAL NOT NULL, dismissed INTEGER NOT NULL DEFAULT 0)""")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_standalone_notices_recipient "
                "ON standalone_notices(recipient, created_at)")
            await db.commit()

    async def add(self, tenant_id, handle, *, id, title, body, kind, definition_id, run_id) -> bool:
        """Store a notice once per ``id``. ``False`` when it already existed."""
        recipient = _recipient(tenant_id, handle)
        async with aiosqlite.connect(self.db_path) as db:
            added = await db.execute(
                "INSERT OR IGNORE INTO standalone_notices "
                "(id, recipient, title, body, kind, definition_id, run_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (id, recipient, title, body, kind, definition_id, run_id, time.time()))
            await db.execute(
                "DELETE FROM standalone_notices WHERE recipient=? AND id NOT IN ("
                "SELECT id FROM standalone_notices WHERE recipient=? ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (recipient, recipient, _KEPT_PER_RECIPIENT))
            await db.commit()
            return added.rowcount > 0

    async def pending(self, tenant_id, handle) -> list[dict]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT id, title, body, kind, definition_id, run_id, created_at FROM standalone_notices "
                "WHERE recipient=? AND dismissed=0 ORDER BY created_at DESC, rowid DESC",
                (_recipient(tenant_id, handle),))).fetchall()
        return [dict(row) for row in rows]

    async def dismiss(self, tenant_id, handle, id) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            changed = await db.execute(
                "UPDATE standalone_notices SET dismissed=1 WHERE id=? AND recipient=? AND dismissed=0",
                (id, _recipient(tenant_id, handle)))
            await db.commit()
            return changed.rowcount > 0
