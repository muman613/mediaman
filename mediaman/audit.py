"""Record catalog activity independently of the lifetime of users and resources."""

import csv
import json
import os
import pwd
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from io import StringIO
from typing import NamedTuple
from uuid import uuid4


class Actor(NamedTuple):
    """Identify the principal and entry point without storing credentials."""

    name: str
    kind: str
    channel: str


def _local_account():
    """Use the effective OS identity, including containers with an unmapped UID."""
    uid = os.geteuid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


LOCAL = Actor(_local_account(), "local", "local")
ADMIN = Actor("Administrator", "admin", "web")

# Snapshots deliberately have no foreign keys. A deletion must preserve its history.
SCHEMA = """
CREATE TABLE IF NOT EXISTS transaction_log (
    id TEXT PRIMARY KEY,
    occurred_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    channel TEXT NOT NULL,
    action TEXT NOT NULL,
    container TEXT,
    resource_id TEXT,
    filename TEXT,
    copy_id TEXT,
    details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transactions_by_time ON transaction_log(occurred_at, id);
CREATE INDEX IF NOT EXISTS transactions_by_actor ON transaction_log(actor, occurred_at, id);
CREATE INDEX IF NOT EXISTS transactions_by_resource ON transaction_log(resource_id);
CREATE INDEX IF NOT EXISTS transactions_by_copy ON transaction_log(copy_id);
"""


def record(db, actor, action, *, container=None, resource=None, copy_id=None, **details):
    """Append an event using the caller's transaction and the current UTC time."""
    resource = resource or {}
    if resource.get("folder"):
        details["folder"] = resource["folder"]
    db.execute(
        """INSERT INTO transaction_log
           (id, occurred_at, actor, actor_kind, channel, action, container,
            resource_id, filename, copy_id, details)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (uuid4().hex, datetime.now(timezone.utc).isoformat(timespec="microseconds"),
         *actor, action, resource.get("container", container), resource.get("id"),
         resource.get("filename"), copy_id, json.dumps(details)),
    )


def record_pending(path, actor, action, **details):
    """Persist an access event independently of a busy SQLite catalog."""
    with closing(sqlite3.connect(path)) as db, db:
        for statement in SCHEMA.strip().split(";"):
            if statement:
                db.execute(statement)
        record(db, actor, action, **details)


def attach_pending(db, path, *, merge=False):
    """Merge pending events in the caller's write transaction or expose them to a reader."""
    if not path.is_file():
        return
    db.execute("ATTACH DATABASE ? AS pending", (str(path),))
    # A reader may arrive between file creation and the first committed event.
    if not db.execute("SELECT 1 FROM pending.sqlite_master WHERE name = 'transaction_log'").fetchone():
        return
    if not db.execute("SELECT 1 FROM pending.transaction_log LIMIT 1").fetchone():
        return
    if merge:
        # Stable IDs make replay safe even if a previous merge was interrupted.
        db.execute("""INSERT INTO main.transaction_log SELECT * FROM pending.transaction_log
                      WHERE true ON CONFLICT(id) DO NOTHING""")
        db.execute("DELETE FROM pending.transaction_log")
    else:
        # A history request can run while the catalog writer is still busy.
        db.execute("""CREATE TEMP VIEW transaction_log AS
                      SELECT * FROM main.transaction_log UNION SELECT * FROM pending.transaction_log""")


_COLUMNS = (
    "id", "occurred_at", "actor", "actor_kind", "channel", "action", "container",
    "resource_id", "filename", "copy_id", "details",
)


def _rows(db, *, actor="", resource_id="", before="", limit=None):
    """Select a single ordered snapshot for either a page or the complete export."""
    conditions = []
    params = []
    if actor:
        conditions.append("actor = ?")
        params.append(actor)
    if resource_id:
        conditions.append("(resource_id = ? OR copy_id = ?)")
        params.extend((resource_id, resource_id))
    if before:
        conditions.append(
            "(occurred_at, id) < (SELECT occurred_at, id FROM transaction_log WHERE id = ?)"
        )
        params.append(before)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    query = "SELECT " + ", ".join(_COLUMNS) + " FROM transaction_log" + where
    query += " ORDER BY occurred_at DESC, id DESC"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return db.execute(query, params)


def read(db, *, actor="", resource_id="", before="", limit=50):
    """Return newest events first, using an event ID as the exclusive page boundary."""
    rows = _rows(db, actor=actor, resource_id=resource_id, before=before, limit=limit)
    return [dict(row, details=json.loads(row["details"])) for row in rows]


def _csv_cell(value):
    """Keep user-controlled text from being evaluated as a spreadsheet formula."""
    if value and (
        value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + value
    return value


def write_csv(db, output, **filters):
    """Write UTF-8 CSV to a binary file and return the number of exported events."""
    buffer = StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(_COLUMNS)
    count = 0
    for row in _rows(db, **filters):
        writer.writerow(_csv_cell(value) for value in row)
        count += 1
        if buffer.tell() >= 65536:
            output.write(buffer.getvalue().encode("utf-8"))
            buffer.seek(0)
            buffer.truncate()
    output.write(buffer.getvalue().encode("utf-8"))
    return count
