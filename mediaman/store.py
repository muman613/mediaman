"""Persist identities, profile permissions and immutable media in a database."""

import hashlib
import json
import mimetypes
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2.extras import DictCursor

from . import audit
from .metadata import media_summary
from .probe import probe

_CHUNK_SIZE = 1024 * 1024
# Retain legacy grants for migration. A file grant must never expand to a whole container.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS containers (
    name TEXT PRIMARY KEY,
    public INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS container_changes (
    container TEXT PRIMARY KEY REFERENCES containers(name),
    revision TEXT NOT NULL,
    pending INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS library_revision (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS container_uploads (
    container TEXT PRIMARY KEY REFERENCES containers(name)
);
CREATE TABLE IF NOT EXISTS grants (
    container TEXT NOT NULL REFERENCES containers(name),
    client TEXT NOT NULL,
    digest BLOB NOT NULL UNIQUE,
    PRIMARY KEY (container, client)
);
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    container TEXT NOT NULL REFERENCES containers(name),
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size BIGINT NOT NULL,
    folder TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS resources_by_container ON resources(container, filename);
CREATE TABLE IF NOT EXISTS resource_descriptions (
    resource_id TEXT PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,
    description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_objects (
    id TEXT PRIMARY KEY,
    modified BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_metadata (
    media_id TEXT PRIMARY KEY REFERENCES media_objects(id) ON DELETE CASCADE,
    summary TEXT NOT NULL,
    report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_media (
    resource_id TEXT PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,
    media_id TEXT NOT NULL REFERENCES media_objects(id)
);
CREATE INDEX IF NOT EXISTS resource_media_by_object ON resource_media(media_id);
CREATE TABLE IF NOT EXISTS media_chunks (
    media_id TEXT NOT NULL REFERENCES media_objects(id),
    position BIGINT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY (media_id, position)
);
CREATE TABLE IF NOT EXISTS video_posters (
    resource_id TEXT PRIMARY KEY REFERENCES resources(id) ON DELETE CASCADE,
    jpeg BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    name TEXT PRIMARY KEY,
    digest BLOB UNIQUE,
    disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS profiles (
    name TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS memberships (
    username TEXT NOT NULL REFERENCES users(name),
    profile TEXT NOT NULL REFERENCES profiles(name),
    PRIMARY KEY (username, profile)
);
CREATE TABLE IF NOT EXISTS container_permissions (
    container TEXT NOT NULL REFERENCES containers(name),
    profile TEXT NOT NULL REFERENCES profiles(name),
    can_upload INTEGER NOT NULL,
    can_manage INTEGER NOT NULL,
    PRIMARY KEY (container, profile)
);
CREATE TABLE IF NOT EXISTS resource_creators (
    resource_id TEXT PRIMARY KEY REFERENCES resources(id),
    username TEXT NOT NULL REFERENCES users(name)
);
CREATE TABLE IF NOT EXISTS read_permissions (
    resource_id TEXT NOT NULL REFERENCES resources(id),
    profile TEXT NOT NULL REFERENCES profiles(name),
    PRIMARY KEY (resource_id, profile)
);
CREATE TABLE IF NOT EXISTS manage_permissions (
    resource_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    PRIMARY KEY (resource_id, profile),
    FOREIGN KEY (resource_id, profile) REFERENCES read_permissions(resource_id, profile)
        ON DELETE CASCADE
);
""" + audit.SCHEMA

# Combine rights across memberships, including containers that have no resources yet.
_PRINCIPAL = """
WITH principal AS (
    SELECT c.name, c.public, u.name AS username, g.client AS legacy_client,
           COUNT(permission.profile) AS profile_count,
           MAX(COALESCE(permission.can_upload, 0)) AS can_upload,
           MAX(COALESCE(permission.can_manage, 0)) AS can_manage
    FROM containers AS c
    LEFT JOIN users AS u ON u.digest = ? AND u.disabled = 0
    LEFT JOIN grants AS g ON g.container = c.name AND g.digest = ?
    LEFT JOIN memberships AS member ON member.username = u.name
    LEFT JOIN container_permissions AS permission
      ON permission.container = c.name AND permission.profile = member.profile
    WHERE c.name = COALESCE(?, c.name)
      AND (CAST(? AS TEXT) IS NULL OR c.name = (SELECT container FROM resources WHERE id = ?))
    GROUP BY c.name, c.public, u.name, g.client
)
"""
# Keep the container row for empty results so the API can distinguish missing credentials.
_VISIBLE = _PRINCIPAL + """
SELECT p.name AS container_name, p.public, p.username, p.legacy_client,
       p.profile_count, p.can_upload,
       media.modified, r.id, r.container, r.folder, r.filename, r.media_type, r.size,
       r.container || '/' || CASE WHEN r.folder = '' THEN '' ELSE r.folder || '/' END
           || r.filename AS path,
       creator.username AS creator, COALESCE(info.description, '') AS description,
       p.can_manage, metadata.summary,
       CASE WHEN ? <> 0 THEN metadata.report END AS report
FROM principal AS p
LEFT JOIN resources AS r ON r.container = p.name
    AND (CAST(? AS TEXT) IS NULL OR r.id = ?)
    AND (CAST(? AS TEXT) IS NULL OR (r.folder = ? AND r.filename = ?))
    AND (
        ? <> 0 OR p.public <> 0 OR p.profile_count > 0 OR (
            p.legacy_client IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM resource_creators WHERE resource_id = r.id
            )
        )
    )
LEFT JOIN resource_creators AS creator ON creator.resource_id = r.id
LEFT JOIN resource_descriptions AS info ON info.resource_id = r.id
LEFT JOIN resource_media AS link ON link.resource_id = r.id
LEFT JOIN media_objects AS media ON media.id = link.media_id
LEFT JOIN media_metadata AS metadata ON metadata.media_id = link.media_id
ORDER BY r.container, r.folder, r.filename, r.id
"""

_RESOURCE_FIELDS = ("id", "path", "folder", "filename", "media_type", "size", "creator", "description")


def _last_modified(row):
    """Format the media timestamp in UTC for file listings."""
    if row["modified"] is None:
        return None
    return datetime.fromtimestamp(row["modified"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resource_metadata(row):
    """Project the same file metadata for the local CLI and HTTP listings."""
    metadata = {key: row[key] for key in _RESOURCE_FIELDS}
    metadata["last_modified"] = _last_modified(row)
    if row["summary"]:
        metadata["properties"] = json.loads(row["summary"])
    if row["report"]:
        metadata["ffprobe"] = json.loads(row["report"])
    return metadata


def _validate_folder(folder):
    """Accept the root or a relative path of printable, nonempty folder names."""
    if not isinstance(folder, str) or folder and any(
        not part or not part.isprintable() or part in (".", "..") or "\\" in part
        for part in folder.split("/")
    ):
        raise ValueError("Use a relative folder path with printable names separated by slashes.")


def folder_paths(resources):
    """List each occupied folder and its ancestors once, excluding the container root."""
    folders = set()
    for resource in resources:
        folder = resource["folder"]
        while folder and folder not in folders:
            folders.add(folder)
            folder = folder.rpartition("/")[0]
    return sorted(folders)


def _media_type(filename):
    """Apply the same filename validation and type detection to imports and renames."""
    if (not filename or not filename.isprintable() or filename in (".", "..")
            or "/" in filename or "\\" in filename):
        raise ValueError("Choose a printable filename without a path.")
    media_type, encoding = mimetypes.guess_type(filename)
    if not media_type and filename.lower().endswith(".webp"):
        return "image/webp"
    return "application/octet-stream" if encoding or not media_type else media_type


def _changed(db, *containers):
    """Signal committed changes, including access changes without a container write."""
    for container in sorted(set(containers)):
        db.execute(
            """INSERT INTO container_changes (container, revision, pending) VALUES (?, ?, 1)
               ON CONFLICT (container) DO UPDATE SET revision = excluded.revision, pending = 1""",
            (container, uuid4().hex),
        )
    # One small row lets the server detect writes from other processes without
    # scanning the catalog or reacting to audit entries and MQTT acknowledgments.
    db.execute(
        """INSERT INTO library_revision (id, revision) VALUES (1, ?)
           ON CONFLICT (id) DO UPDATE SET revision = excluded.revision""",
        (uuid4().hex,),
    )


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


class _PostgresCursor(DictCursor):
    """Use the same positional parameters and named rows as SQLite."""

    def execute(self, query, params=None):
        """Bind values with psycopg2 and return the cursor for fetching."""
        super().execute(query.replace("?", "%s"), params)
        return self


class Store:
    """Manage a PostgreSQL or SQLite media catalog."""

    def __init__(self, root: Path, backend: str | None = None):
        """Select the database and initialize its schema and legacy media."""
        self.backend = backend or os.getenv("MEDIAMAN_BACKEND", "postgresql")
        self.root = root.expanduser().resolve()
        self._pending_audit = self.root / "pending-audit.sqlite3"
        if self.backend == "sqlite":
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif self.backend == "postgresql":
            self.url = os.getenv("MEDIAMAN_DATABASE_URL", "postgresql:///mediaman")
            if not self.url.startswith(("postgresql://", "postgres://")):
                raise ValueError("Expected a PostgreSQL URL in MEDIAMAN_DATABASE_URL")
        else:
            raise ValueError("Expected postgresql or sqlite for MEDIAMAN_BACKEND")

        with self._connect() as db:
            if self.backend == "sqlite":
                # SQLite only allows disabling foreign keys before the transaction.
                previous = db.execute("PRAGMA table_info(media_objects)").fetchall()
                if any(row["name"] == "resource_id" for row in previous):
                    db.execute("PRAGMA foreign_keys = OFF")
                db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(media_objects)")}
                schema = _SCHEMA
            else:
                # Serialize concurrent initializers, including the first CREATE TABLE.
                db.execute("SELECT pg_advisory_xact_lock(731210601)")
                columns = {row[0] for row in db.execute(
                    """SELECT attname FROM pg_attribute
                       WHERE attrelid = to_regclass('media_objects')
                         AND attnum > 0 AND NOT attisdropped"""
                )}
                schema = _SCHEMA.replace("BLOB", "BYTEA")
            if "resource_id" in columns:
                self._upgrade_media_objects(db)
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            # Existing catalogs predate account controls. Keep their users enabled.
            user_columns = db.execute("SELECT * FROM users WHERE 1 = 0").description
            if not any(column[0] == "disabled" for column in user_columns):
                db.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
            resource_columns = db.execute("SELECT * FROM resources WHERE 1 = 0").description
            if not any(column[0] == "folder" for column in resource_columns):
                db.execute("ALTER TABLE resources ADD COLUMN folder TEXT NOT NULL DEFAULT ''")
            db.execute(
                "CREATE INDEX IF NOT EXISTS resources_by_path ON resources(container, folder, filename)"
            )
            if "resource_id" in columns:
                db.execute("INSERT INTO resource_media SELECT id, id FROM media_objects")
            elif not columns and self.backend == "sqlite":
                self._upgrade_files(db)
            if self.backend == "sqlite" and "resource_id" in columns:
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Invalid media catalog references.")
            if self.backend == "sqlite":
                audit.attach_pending(db, self._pending_audit, merge=True)

    def _upgrade_media_objects(self, db):
        """Detach existing media IDs from resource lifetimes without copying any chunks."""
        db.execute("ALTER TABLE media_objects RENAME COLUMN resource_id TO id")
        db.execute("ALTER TABLE media_chunks RENAME COLUMN resource_id TO media_id")
        if self.backend == "sqlite":
            db.execute(
                "CREATE TABLE new_media_objects (id TEXT PRIMARY KEY, modified BIGINT NOT NULL)"
            )
            db.execute("INSERT INTO new_media_objects SELECT id, modified FROM media_objects")
            db.execute("DROP TABLE media_objects")
            db.execute("ALTER TABLE new_media_objects RENAME TO media_objects")
        else:
            db.execute("ALTER TABLE media_objects DROP CONSTRAINT media_objects_resource_id_fkey")

    @contextmanager
    def _connect(self, *, streaming=False, cursor_name=None):
        """Close each connection and commit or roll back each write as a unit."""
        if self.backend == "sqlite":
            with closing(sqlite3.connect(self.root / "catalog.sqlite3")) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                yield db
        else:
            with closing(psycopg2.connect(self.url)) as connection:
                if streaming:
                    # Avoid holding a transaction open during playback.
                    connection.autocommit = True
                    with connection.cursor(cursor_factory=_PostgresCursor) as cursor:
                        yield cursor
                else:
                    with connection:
                        with connection.cursor(cursor_name, cursor_factory=_PostgresCursor) as cursor:
                            yield cursor

    def _upgrade_files(self, db):
        """Import missing legacy payloads without removing the original files."""
        for resource_id, size in db.execute("SELECT id, size FROM resources"):
            self._import_legacy(db, self.root, resource_id, size)

    def _import_legacy(self, db, root, resource_id, size):
        if Path(resource_id).name != resource_id or resource_id in ("", ".", ".."):
            raise ValueError("Invalid legacy resource ID")
        path = root / "files" / resource_id
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing or invalid legacy file for {resource_id}")
        if self._write_file(db, resource_id, path) != size:
            raise ValueError(f"Incorrect legacy file size for {resource_id}")

    def _write_file(self, db, resource_id, path):
        with path.open("rb") as source:
            modified = int(os.fstat(source.fileno()).st_mtime)
            return self._write_chunks(db, resource_id, source, modified)

    def _write_chunks(self, db, resource_id, source, modified):
        size = 0
        media_id = uuid4().hex
        db.execute("INSERT INTO media_objects VALUES (?, ?)", (media_id, modified))
        db.execute("INSERT INTO resource_media VALUES (?, ?)", (resource_id, media_id))

        def chunks():
            nonlocal size
            while chunk := source.read(_CHUNK_SIZE):
                db.execute("INSERT INTO media_chunks VALUES (?, ?, ?)", (media_id, size, chunk))
                size += len(chunk)
                yield chunk

        report = probe(chunks())
        if report:
            self._save_metadata(db, media_id, report)
        return size

    def _save_metadata(self, db, media_id, report):
        """Store the listing summary and detailed report together, once per object."""
        return db.execute(
            """INSERT INTO media_metadata (media_id, summary, report) VALUES (?, ?, ?)
               ON CONFLICT (media_id) DO NOTHING""",
            (media_id, json.dumps(media_summary(report)), json.dumps(report)),
        ).rowcount

    def index_metadata(self):
        """Probe existing objects without holding a database write lock during FFprobe."""
        with self._connect() as db:
            pending = db.execute(
                """SELECT link.media_id, MAX(r.size)
                   FROM resource_media AS link JOIN resources AS r ON r.id = link.resource_id
                   LEFT JOIN media_metadata AS metadata ON metadata.media_id = link.media_id
                   WHERE metadata.media_id IS NULL GROUP BY link.media_id"""
            ).fetchall()
        indexed = 0
        for media_id, size in pending:
            report = probe(self._object_chunks(media_id, size))
            if not report:
                continue
            with self._connect() as db:
                # Serialize with deletion of the last reference and other indexers.
                if self.backend == "sqlite":
                    db.execute("BEGIN IMMEDIATE")
                lock = " FOR UPDATE" if self.backend == "postgresql" else ""
                if not db.execute("SELECT id FROM media_objects WHERE id = ?" + lock,
                                  (media_id,)).fetchone():
                    continue
                if self._save_metadata(db, media_id, report):
                    containers = db.execute(
                        """SELECT DISTINCT r.container FROM resources AS r
                           JOIN resource_media AS link ON r.id = link.resource_id
                           WHERE link.media_id = ?""", (media_id,)
                    ).fetchall()
                    _changed(db, *(row[0] for row in containers))
                    indexed += 1
        self.record_access(audit.LOCAL, "index_metadata", count=indexed)
        return indexed

    def _object_chunks(self, media_id, size):
        """Read by object ID so deleting one of several copies cannot interrupt indexing."""
        with self._connect(streaming=True) as db:
            for position in range(0, size, _CHUNK_SIZE):
                row = db.execute(
                    "SELECT data FROM media_chunks WHERE media_id = ? AND position = ?",
                    (media_id, position),
                ).fetchone()
                if not row or len(row[0]) != min(_CHUNK_SIZE, size - position):
                    # A concurrent deletion can remove the final reference mid-read.
                    if not db.execute("SELECT id FROM media_objects WHERE id = ?", (media_id,)).fetchone():
                        return
                    raise OSError(f"Missing media data for {media_id}")
                yield bytes(row[0])

    def migrate_sqlite(self):
        """Copy a legacy or blob-backed SQLite catalog into empty PostgreSQL."""
        if self.backend != "postgresql":
            raise ValueError("Select PostgreSQL as the migration destination")
        source = (self.root / "catalog.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source, uri=True)) as old, self._connect() as db:
            old.execute("BEGIN")
            tables = {
                row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if not {"containers", "resources"} <= tables:
                raise ValueError("Expected a MediaMan SQLite catalog")
            if "transaction_log" in tables:
                audit.attach_pending(old, self._pending_audit)
            # Exclude concurrent imports and permission changes until the copy commits.
            db.execute("LOCK TABLE containers, users, profiles, transaction_log IN EXCLUSIVE MODE")
            for table in ("containers", "users", "profiles", "transaction_log"):
                if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    raise ValueError("Migration requires an empty PostgreSQL catalog")
            for table in (
                "containers", "container_uploads", "users", "profiles", "grants", "resources",
                "memberships", "resource_creators", "resource_descriptions", "read_permissions",
                "manage_permissions", "container_permissions", "container_changes", "transaction_log",
            ):
                if table in tables:
                    rows = old.execute(f"SELECT * FROM {table}")
                    if table == "users" and not any(col[0] == "disabled" for col in rows.description):
                        rows = old.execute("SELECT name, digest, 0 FROM users")
                    if table == "resources" and not any(col[0] == "folder" for col in rows.description):
                        rows = old.execute("SELECT id, container, filename, media_type, size, '' FROM resources")
                    for row in rows:
                        placeholders = ", ".join("?" for _ in row)
                        db.execute(f"INSERT INTO {table} VALUES ({placeholders})", row)
            if "media_objects" in tables:
                self._copy_media(old, db, shared="resource_media" in tables)
                if "media_metadata" in tables:
                    for row in old.execute("SELECT media_id, summary, report FROM media_metadata"):
                        db.execute("INSERT INTO media_metadata VALUES (?, ?, ?)", row)
            else:
                for resource_id, size in old.execute("SELECT id, size FROM resources"):
                    self._import_legacy(db, self.root, resource_id, size)
            _changed(db)
            audit.record(db, audit.LOCAL, "migrate_sqlite")

    def _copy_media(self, old, db, *, shared):
        """Copy each media object once, validating every resource's size and reference."""
        links = (
            """SELECT r.id, r.size, m.id, m.modified FROM resources AS r
               LEFT JOIN resource_media AS link ON link.resource_id = r.id
               LEFT JOIN media_objects AS m ON m.id = link.media_id"""
            if shared else
            """SELECT r.id, r.size, m.resource_id, m.modified FROM resources AS r
               LEFT JOIN media_objects AS m ON m.resource_id = r.id"""
        )
        sizes = {}
        for resource_id, size, media_id, modified in old.execute(links):
            if media_id is None:
                raise ValueError(f"Missing media for {resource_id}")
            if media_id not in sizes:
                sizes[media_id] = size
                db.execute("INSERT INTO media_objects VALUES (?, ?)", (media_id, modified))
                self._copy_chunks(old, db, media_id, size, shared)
            elif sizes[media_id] != size:
                raise ValueError(f"Incorrect media size for {resource_id}")
            db.execute("INSERT INTO resource_media VALUES (?, ?)", (resource_id, media_id))

    def _copy_chunks(self, old, db, media_id, size, shared):
        key = "media_id" if shared else "resource_id"
        copied = 0
        for position, data in old.execute(
            f"SELECT position, data FROM media_chunks WHERE {key} = ? ORDER BY position",
            (media_id,),
        ):
            if position != copied or len(data) != min(_CHUNK_SIZE, size - copied):
                raise ValueError(f"Invalid media chunk for {media_id}")
            db.execute("INSERT INTO media_chunks VALUES (?, ?, ?)", (media_id, position, data))
            copied += len(data)
        if copied != size:
            raise ValueError(f"Incomplete media for {media_id}")

    @contextmanager
    def _history(self, *, cursor_name=None):
        """Read catalog and pending events in one snapshot, including for CSV exports."""
        with self._connect(cursor_name=cursor_name) as db:
            if self.backend == "sqlite" and self._pending_audit.is_file():
                db.execute("BEGIN")
                audit.attach_pending(db, self._pending_audit)
            yield db

    def transactions(self, *, actor="", resource_id="", before="", limit=50) -> list[dict]:
        """Page through the transaction log, including deleted resources and copy targets."""
        with self._history() as db:
            return audit.read(db, actor=actor, resource_id=resource_id, before=before, limit=limit)

    def export_transactions(self, output, **filters):
        """Export matching history in order, fetching PostgreSQL rows in batches."""
        with self._history(cursor_name="transaction_export") as db:
            return audit.write_csv(db, output, **filters)

    def record_access(self, actor, action, **details):
        """Commit one HTTP access event before the response is sent."""
        try:
            with self._connect() as db:
                if self.backend == "sqlite":
                    # A large import can hold the catalog writer for the entire transfer.
                    db.execute("PRAGMA busy_timeout = 0")
                audit.record(db, actor, action, **details)
                if self.backend == "sqlite":
                    audit.attach_pending(db, self._pending_audit, merge=True)
        except sqlite3.OperationalError as error:
            if self.backend != "sqlite" or str(error) != "database is locked":
                raise
            audit.record_pending(self._pending_audit, actor, action, **details)

    @contextmanager
    def change_monitor(self):
        """Reuse a connection for lightweight checks without holding a read transaction."""
        with self._connect(streaming=True) as db:
            def revision():
                row = db.execute("SELECT revision FROM library_revision WHERE id = 1").fetchone()
                return row[0] if row else None

            yield revision

    def pending_changes(self):
        """Read the latest committed change awaiting publication for each container."""
        with self._connect() as db:
            return db.execute(
                "SELECT container, revision FROM container_changes WHERE pending = 1"
            ).fetchall()

    def acknowledge_change(self, container, revision):
        """Preserve any newer change committed while the broker acknowledged this one."""
        with self._connect() as db:
            db.execute(
                "UPDATE container_changes SET pending = 0 WHERE container = ? AND revision = ?",
                (container, revision),
            )

    def change_state(self, digest, *, admin=False):
        """Return opaque revisions for the current reader's accessible containers."""
        with self._connect() as db:
            rows = db.execute(
                _PRINCIPAL + """SELECT p.*, c.revision FROM principal AS p
                                LEFT JOIN container_changes AS c ON c.container = p.name
                                ORDER BY p.name""",
                (digest, digest, None, None, None),
            ).fetchall()
            if digest and not admin and not any(row["username"] or row["legacy_client"] for row in rows):
                if rows or not self.identify(digest):
                    raise PermissionError("Invalid token")
            containers = {}
            for row in rows:
                name = row["name"]
                revision = row["revision"]
                if not (admin or row["public"] or row["profile_count"]):
                    if not row["legacy_client"]:
                        continue
                    # Legacy grants cover only older files within a private container.
                    visible = self._visible_rows(db, digest, name, None, False)
                    revision = [_resource_metadata(item) for item in visible if item["id"] is not None]
                # Include effective rights so membership changes also invalidate the view.
                state = (revision, row["can_upload"], row["can_manage"])
                containers[name] = _digest(json.dumps(state)).hex()
        return {"revision": _digest(json.dumps(containers)).hex(), "containers": containers}

    def create(self, container: str, public: bool = False, *, actor=audit.LOCAL) -> None:
        """Create a container with optional public read access."""
        with self._connect() as db:
            db.execute("INSERT INTO containers VALUES (?, ?)", (container, int(public)))
            _changed(db, container)
            audit.record(db, actor, "create_container", container=container, public=public)

    def container_access(self, digest: bytes) -> dict[str, dict]:
        """Resolve all readable containers and their effective rights, including empty ones."""
        with self._connect() as db:
            rows = db.execute(
                _PRINCIPAL + """SELECT name, public, can_upload, can_manage FROM principal
                                WHERE public <> 0 OR profile_count > 0 ORDER BY name""",
                (digest, digest, None, None, None),
            )
            return {row["name"]: dict(row) for row in rows}

    def create_user(self, username: str, *, actor=audit.LOCAL) -> None:
        """Register a user whose credentials can be issued separately."""
        with self._connect() as db:
            db.execute("INSERT INTO users (name) VALUES (?)", (username,))
            audit.record(db, actor, "create_user", username=username)

    def set_user_disabled(self, username: str, disabled: bool, *, actor=audit.LOCAL) -> None:
        """Suspend or restore account access while retaining the token and memberships."""
        with self._connect() as db:
            result = db.execute(
                "UPDATE users SET disabled = ? WHERE name = ?", (int(disabled), username)
            )
            if not result.rowcount:
                raise ValueError("Unknown user")
            _changed(db)
            action = "disable_user" if disabled else "enable_user"
            audit.record(db, actor, action, username=username)

    def identify(self, digest: bytes) -> str | None:
        """Resolve a current token only for an enabled account."""
        with self._connect() as db:
            row = db.execute(
                "SELECT name FROM users WHERE digest = ? AND disabled = 0", (digest,)
            ).fetchone()
            return row[0] if row else None

    def account_directory(self, token: str) -> tuple[audit.Actor, dict]:
        """Read only the enabled caller's account and memberships in one snapshot."""
        with self._connect() as db:
            rows = db.execute(
                """SELECT u.name, m.profile,
                          EXISTS (SELECT 1 FROM resource_creators WHERE username = u.name)
                   FROM users AS u
                   LEFT JOIN memberships AS m ON m.username = u.name
                   WHERE u.digest = ? AND u.disabled = 0
                   ORDER BY m.profile""", (_digest(token),)
            ).fetchall()
        if not rows:
            raise PermissionError("Invalid token")
        name = rows[0][0]
        profiles = {profile: [name] for _, profile, _ in rows if profile is not None}
        account = {
            "active": True, "disabled": False, "creator": bool(rows[0][2]), "profiles": list(profiles),
        }
        return audit.Actor(name, "user", "api"), {"users": {name: account}, "profiles": profiles}

    def directory(self) -> dict:
        """Return administrative lists without exposing stored credentials."""
        with self._connect() as db:
            users = {
                name: {
                    "active": bool(active), "disabled": bool(disabled),
                    "creator": bool(creator), "profiles": [],
                }
                for name, active, disabled, creator in db.execute(
                    """SELECT name, digest IS NOT NULL, disabled,
                              EXISTS (SELECT 1 FROM resource_creators WHERE username = users.name)
                       FROM users ORDER BY name"""
                )
            }
            profiles = {
                name: [] for (name,) in db.execute("SELECT name FROM profiles ORDER BY name")
            }
            for name, profile in db.execute(
                "SELECT username, profile FROM memberships ORDER BY username, profile"
            ):
                users[name]["profiles"].append(profile)
                profiles[profile].append(name)
            containers = {
                name: bool(public)
                for name, public in db.execute("SELECT name, public FROM containers ORDER BY name")
            }
            grants = {name: {} for name in containers}
            for name, profile, upload, manage in db.execute(
                """SELECT container, profile, can_upload, can_manage
                   FROM container_permissions ORDER BY profile"""
            ):
                grants[name][profile] = {
                    "members": profiles[profile], "upload": bool(upload), "manage": bool(manage)
                }
        return {"users": users, "profiles": profiles, "containers": containers, "grants": grants}

    def delete_user(self, username: str, *, actor=audit.LOCAL) -> None:
        """Remove an account and its memberships while preserving creator records."""
        with self._connect() as db:
            db.execute("DELETE FROM memberships WHERE username = ?", (username,))
            result = db.execute(
                """DELETE FROM users WHERE name = ?
                   AND NOT EXISTS (SELECT 1 FROM resource_creators WHERE username = ?)""",
                (username, username),
            )
            if not result.rowcount:
                raise ValueError("This account is missing or owns resources. Revoke its token instead.")
            _changed(db)
            audit.record(db, actor, "delete_user", username=username)

    def issue_token(self, username: str, *, actor=audit.LOCAL) -> str:
        """Rotate the user's bearer token and return its plaintext once."""
        token = secrets.token_urlsafe(32)
        with self._connect() as db:
            result = db.execute(
                "UPDATE users SET digest = ? WHERE name = ?", (_digest(token), username)
            )
            if not result.rowcount:
                raise ValueError("Unknown user")
            _changed(db)
            audit.record(db, actor, "issue_token", username=username)
        return token

    def revoke_token(self, username: str, *, actor=audit.LOCAL) -> None:
        """Invalidate the user's token while retaining attribution and memberships."""
        with self._connect() as db:
            result = db.execute("UPDATE users SET digest = NULL WHERE name = ?", (username,))
            if not result.rowcount:
                raise ValueError("Unknown user")
            _changed(db)
            audit.record(db, actor, "revoke_token", username=username)

    def create_profile(self, profile: str, *, actor=audit.LOCAL) -> None:
        """Register a profile with no initial resource permissions."""
        with self._connect() as db:
            db.execute("INSERT INTO profiles VALUES (?)", (profile,))
            audit.record(db, actor, "create_profile", profile=profile)

    def assign(self, username: str, profile: str, *, actor=audit.LOCAL) -> None:
        """Give a user the container permissions of a profile."""
        with self._connect() as db:
            db.execute("INSERT INTO memberships VALUES (?, ?)", (username, profile))
            _changed(db)
            audit.record(db, actor, "assign_profile", username=username, profile=profile)

    def unassign(self, username: str, profile: str, *, actor=audit.LOCAL) -> None:
        """Remove one profile from a user."""
        with self._connect() as db:
            result = db.execute(
                "DELETE FROM memberships WHERE username = ? AND profile = ?", (username, profile)
            )
            if not result.rowcount:
                raise ValueError("No such membership")
            _changed(db)
            audit.record(db, actor, "unassign_profile", username=username, profile=profile)

    def allow(
        self, container: str, profile: str, *, upload: bool = False, manage: bool = False,
        actor=audit.LOCAL,
    ) -> None:
        """Grant container read access and optional upload and management rights."""
        with self._connect() as db:
            db.execute(
                """INSERT INTO container_permissions VALUES (?, ?, ?, ?)
                   ON CONFLICT (container, profile) DO UPDATE SET
                   can_upload = excluded.can_upload, can_manage = excluded.can_manage""",
                (container, profile, int(upload), int(manage)),
            )
            _changed(db, container)
            audit.record(db, actor, "set_permissions", container=container, profile=profile,
                         upload=upload, manage=manage)

    def deny(self, container: str, profile: str, *, actor=audit.LOCAL) -> None:
        """Withdraw one profile's access to a container."""
        with self._connect() as db:
            result = db.execute(
                "DELETE FROM container_permissions WHERE container = ? AND profile = ?",
                (container, profile),
            )
            if not result.rowcount:
                raise ValueError("No such container permission")
            _changed(db, container)
            audit.record(db, actor, "remove_permissions", container=container, profile=profile)

    def permissions(self, container: str) -> dict:
        """Report container visibility and the rights and members of each assigned profile."""
        directory = self.directory()
        if container not in directory["containers"]:
            raise ValueError("Unknown container")
        with self._connect() as db:
            clients = db.execute(
                "SELECT client FROM grants WHERE container = ? ORDER BY client", (container,)
            ).fetchall()
            audit.record(db, audit.LOCAL, "view_permissions", container=container)
        return {
            "public": directory["containers"][container],
            "profiles": directory["grants"][container],
            "legacy_clients": [client["client"] for client in clients],
        }

    def revoke(self, container: str, client: str) -> None:
        """Remove a legacy application's read grant from one container."""
        with self._connect() as db:
            result = db.execute(
                "DELETE FROM grants WHERE container = ? AND client = ?", (container, client)
            )
            if not result.rowcount:
                raise ValueError("No such grant")
            _changed(db, container)
            audit.record(db, audit.LOCAL, "revoke_grant", container=container, client=client)

    def add(
        self, container: str, source: Path, creator: str, description: str = "", *, folder: str = "",
    ) -> str:
        """Import a file into a container's root or a nested folder."""
        if not source.is_file():
            raise ValueError("Expected a regular file")
        with source.open("rb") as incoming:
            modified = int(os.fstat(incoming.fileno()).st_mtime)
            return self.import_media(
                container, source.name, incoming, creator, modified, description=description,
                folder=folder,
            )

    def import_media(
        self, container, filename, incoming, creator, modified=None, *, description: str = "",
        actor=audit.LOCAL, folder: str = "", unique=False,
    ) -> str:
        """Import an uploaded stream, attribution and description in one transaction."""
        with self._connect() as db:
            if unique:
                filename = self._upload_name(db, container, folder, filename)
            return self._save_media(
                db, container, filename, incoming, creator, description, actor, modified, folder
            )

    def user_upload(
        self, container: str, filename: str, incoming, digest: bytes, *, description: str = "",
        channel="api", folder: str = "",
    ) -> str:
        """Return the ID of an authorized upload."""
        return self.receive_upload(
            container, filename, incoming, digest, description=description, channel=channel, folder=folder
        )["id"]

    def receive_upload(
        self, container, filename, incoming, digest, *, description="", channel="api", folder="",
    ):
        """Authorize and store an upload, returning its ID and allocated filename."""
        with self._connect() as db:
            # Serialize policy changes with the upload on both database backends.
            if self.backend == "sqlite":
                db.execute("BEGIN IMMEDIATE")
            creator = self._require_permission(db, container, digest, upload=True)
            actor = audit.Actor(creator, "user", channel)
            filename = self._upload_name(db, container, folder, filename)
            resource_id = self._save_media(
                db, container, filename, incoming, creator, description, actor, folder=folder
            )
            return {"id": resource_id, "filename": filename}

    def _upload_name(self, db, container, folder, filename):
        """Reserve a name against all uploads, including files hidden from the uploader."""
        _media_type(filename)
        _validate_folder(folder)
        if self.backend == "postgresql":
            # A separate query after the lock sees the previous uploader's commit.
            db.execute("SELECT name FROM containers WHERE name = ? FOR NO KEY UPDATE", (container,))
        elif not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        names = {row[0] for row in db.execute(
            "SELECT filename FROM resources WHERE container = ? AND folder = ?", (container, folder)
        )}
        stem, extension = os.path.splitext(filename)
        candidate = filename
        number = 2
        while candidate in names:
            candidate = f"{stem} ({number}){extension}"
            number += 1
        return candidate

    def _require_permission(self, db, container, digest, *, upload):
        """Lock the membership and grant authorizing a write until the transaction commits."""
        right = "can_upload" if upload else "can_manage"
        query = f"""SELECT u.name FROM users AS u
                    JOIN memberships AS member ON member.username = u.name
                    JOIN container_permissions AS permission ON permission.profile = member.profile
                    WHERE u.digest = ? AND u.disabled = 0
                      AND permission.container = ? AND permission.{right} <> 0"""
        if self.backend == "postgresql":
            query += " FOR SHARE"
        row = db.execute(query, (digest, container)).fetchone()
        if not row:
            raise PermissionError("Insufficient container permissions.")
        return row[0]

    def _save_media(
        self, db, container, filename, incoming, creator, description, actor, modified=None,
        folder="",
    ):
        _validate_folder(folder)
        media_type = _media_type(filename)
        resource_id = uuid4().hex
        db.execute(
            "INSERT INTO resources (id, container, filename, media_type, size, folder) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (resource_id, container, filename, media_type, 0, folder),
        )
        db.execute("INSERT INTO resource_creators VALUES (?, ?)", (resource_id, creator))
        if description:
            self._set_description(db, resource_id, description)
        if modified is None:
            modified = int(time.time())
        size = self._write_chunks(db, resource_id, incoming, modified)
        db.execute("UPDATE resources SET size = ? WHERE id = ?", (size, resource_id))
        _changed(db, container)
        audit.record(
            db, actor, "import" if actor.kind == "local" else "upload",
            resource={"id": resource_id, "filename": filename, "container": container, "folder": folder},
            creator=creator, size=size, description=description.strip(),
        )
        return resource_id

    def _set_description(self, db, resource_id, description):
        if "\x00" in description:
            raise ValueError("Descriptions cannot contain null characters.")
        description = description.strip()
        if description:
            db.execute(
                """INSERT INTO resource_descriptions VALUES (?, ?)
                   ON CONFLICT (resource_id) DO UPDATE SET description = excluded.description""",
                (resource_id, description),
            )
        else:
            db.execute("DELETE FROM resource_descriptions WHERE resource_id = ?", (resource_id,))

    def _lock_resource(self, db, resource_id, digest, actor):
        """Serialize changes and check the current user's rights in the write transaction."""
        if self.backend == "sqlite":
            db.execute("BEGIN IMMEDIATE")
        query = """SELECT r.id, r.filename, r.container, r.folder, r.media_type, link.media_id
                   FROM resources AS r
                   JOIN resource_media AS link ON link.resource_id = r.id WHERE r.id = ?"""
        if self.backend == "postgresql":
            query += " FOR UPDATE"
        resource = db.execute(query, (resource_id,)).fetchone()
        if not resource:
            raise ValueError("Resource no longer exists.")
        if digest is not None:
            username = self._require_permission(db, resource["container"], digest, upload=False)
            channel = "web" if actor is audit.LOCAL else actor.channel
            actor = audit.Actor(username, "user", channel)
        return dict(resource), actor

    def transfer_resource(
        self, resource_id: str, container: str, *, copy: bool, digest: bytes | None = None,
        actor=audit.LOCAL, folder: str = "",
    ) -> str:
        """Move a resource or create an independent reference to the same media."""
        with self._connect() as db:
            resource, actor = self._lock_resource(db, resource_id, digest, actor)
            _validate_folder(folder)
            if container == resource["container"] and folder == resource["folder"]:
                raise ValueError("Choose a different container or folder.")
            if digest is not None:
                self._require_permission(db, container, digest, upload=True)
            elif not db.execute("SELECT 1 FROM containers WHERE name = ?", (container,)).fetchone():
                raise ValueError("Unknown container.")
            destination = {"destination": container}
            if folder:
                destination["destination_folder"] = folder
            if not copy:
                db.execute(
                    "UPDATE resources SET container = ?, folder = ? WHERE id = ?",
                    (container, folder, resource_id),
                )
                _changed(db, resource["container"], container)
                audit.record(db, actor, "move", resource=resource, **destination)
                return resource_id

            new_id = uuid4().hex
            db.execute(
                """INSERT INTO resources (id, container, filename, media_type, size, folder)
                   SELECT ?, ?, filename, media_type, size, ? FROM resources WHERE id = ?""",
                (new_id, container, folder, resource_id),
            )
            db.execute("INSERT INTO resource_media VALUES (?, ?)", (new_id, resource["media_id"]))
            db.execute(
                """INSERT INTO resource_descriptions
                   SELECT ?, description FROM resource_descriptions WHERE resource_id = ?""",
                (new_id, resource_id),
            )
            db.execute(
                """INSERT INTO resource_creators
                   SELECT ?, username FROM resource_creators WHERE resource_id = ?""",
                (new_id, resource_id),
            )
            _changed(db, container)
            audit.record(db, actor, "copy", resource=resource, copy_id=new_id, **destination)
            return new_id

    def rename_resource(
        self, resource_id: str, filename: str, *, digest: bytes | None = None, actor=audit.LOCAL
    ) -> None:
        """Rename one resource and update its media type under the management lock."""
        with self._connect() as db:
            resource, actor = self._lock_resource(db, resource_id, digest, actor)
            if filename == resource["filename"]:
                return
            media_type = _media_type(filename)
            db.execute(
                "UPDATE resources SET filename = ?, media_type = ? WHERE id = ?",
                (filename, media_type, resource_id),
            )
            if media_type != resource["media_type"]:
                db.execute("DELETE FROM video_posters WHERE resource_id = ?", (resource_id,))
            _changed(db, resource["container"])
            audit.record(db, actor, "rename", resource=resource, new_filename=filename)

    def edit_description(
        self, resource_id: str, description: str, *, digest: bytes | None = None,
        actor=audit.LOCAL,
    ) -> None:
        """Change or clear a description. A missing digest denotes a trusted administrator."""
        with self._connect() as db:
            resource, actor = self._lock_resource(db, resource_id, digest, actor)
            row = db.execute(
                "SELECT description FROM resource_descriptions WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            previous = row[0] if row else ""
            if previous == description.strip():
                return
            self._set_description(db, resource_id, description)
            _changed(db, resource["container"])
            audit.record(db, actor, "edit_description", resource=resource,
                         before=previous, after=description.strip())

    def delete_resource(
        self, resource_id: str, *, digest: bytes | None = None, actor=audit.LOCAL
    ) -> None:
        """Remove the resource and reclaim media only after its last reference is gone."""
        with self._connect() as db:
            resource, actor = self._lock_resource(db, resource_id, digest, actor)
            media_id = resource["media_id"]
            # Concurrent deletions of different references must agree on the last one.
            if self.backend == "postgresql":
                db.execute("SELECT id FROM media_objects WHERE id = ? FOR UPDATE", (media_id,))
            for table in ("read_permissions", "resource_creators"):
                db.execute(f"DELETE FROM {table} WHERE resource_id = ?", (resource_id,))
            db.execute("DELETE FROM resources WHERE id = ?", (resource_id,))
            remaining = db.execute(
                "SELECT 1 FROM resource_media WHERE media_id = ? LIMIT 1", (media_id,)
            ).fetchone()
            if not remaining:
                db.execute("DELETE FROM media_chunks WHERE media_id = ?", (media_id,))
                db.execute("DELETE FROM media_objects WHERE id = ?", (media_id,))
            _changed(db, resource["container"])
            audit.record(db, actor, "delete", resource=resource)

    def video_poster(self, resource_id: str) -> bytes | None:
        """Read a cached poster, including an empty result for an undecodable video."""
        with self._connect() as db:
            row = db.execute(
                "SELECT jpeg FROM video_posters WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            return bytes(row[0]) if row else None

    def cache_video_poster(self, resource_id: str, jpeg: bytes, *, media_type=None) -> None:
        """Cache the first result if the resource still has the type used for extraction."""
        # Hold the resource through the insert so a concurrent rename either
        # invalidates this result or prevents the old decoder from caching it.
        lock = " FOR SHARE" if self.backend == "postgresql" else ""
        with self._connect() as db:
            db.execute(
                "INSERT INTO video_posters (resource_id, jpeg) "
                "SELECT id, ? FROM resources WHERE id = ? AND media_type = COALESCE(?, media_type)"
                + lock + " "
                "ON CONFLICT (resource_id) DO NOTHING",
                (jpeg, resource_id, media_type),
            )

    def stream(self, resource_id: str, start: int, length: int):
        """Yield only the requested bytes of an already authorized resource."""
        position = start - start % _CHUNK_SIZE
        offset = start - position
        with self._connect(streaming=True) as db:
            while length:
                row = db.execute(
                    """SELECT chunk.data FROM resource_media AS link
                       JOIN media_chunks AS chunk ON chunk.media_id = link.media_id
                       WHERE link.resource_id = ? AND chunk.position = ?""",
                    (resource_id, position),
                ).fetchone()
                if not row or len(row[0]) < min(_CHUNK_SIZE, offset + length):
                    raise OSError(f"Missing media data for {resource_id}")
                chunk = bytes(row[0][offset:offset + length])
                yield chunk
                length -= len(chunk)
                position += _CHUNK_SIZE
                offset = 0

    def browse(self, digest: bytes, *, admin: bool, resource_id: str | None = None,
               include_report=False) -> list[dict]:
        """Read browser metadata across containers using the API's visibility rules."""
        with self._connect() as db:
            rows = self._visible_rows(db, digest, None, resource_id, admin, include_report=include_report)
        resources = []
        for row in rows:
            if row["id"] is not None:
                resource = dict(row, **_resource_metadata(row))
                del resource["summary"], resource["report"]
                resources.append(resource)
        return resources

    def _visible_rows(self, db, digest, container, resource_id, admin, path=None, *, include_report=False):
        # Resolve a global ID to its container in the same snapshot as the permission check.
        global_id = resource_id if container is None else None
        folder = filename = None
        if path is not None:
            folder, _, filename = path.rpartition("/")
        params = (
            digest, digest, container, global_id, global_id,
            int(include_report), resource_id, resource_id, folder, folder, filename, int(admin),
        )
        return db.execute(_VISIBLE, params).fetchall()

    def list_files(self, container=None) -> list[dict]:
        """List all resource metadata for a local operator, optionally in one container."""
        with self._connect() as db:
            rows = self._visible_rows(db, b"", container, None, True)
            if container and not rows:
                raise ValueError("Unknown container")
            files = [
                dict(_resource_metadata(row), container=row["container"])
                for row in rows if row["id"] is not None
            ]
            audit.record(db, audit.LOCAL, "list_files", container=container, count=len(files))
            return files

    def api_catalog(self, token: str) -> tuple[audit.Actor, dict]:
        """Discover readable containers and files using the same snapshot as downloads."""
        digest = _digest(token)
        with self._connect() as db:
            rows = self._visible_rows(db, digest, None, None, False)
        # An empty catalog has no container row from which to resolve the user.
        username = rows[0]["username"] if rows else self.identify(digest)
        legacy = next((row["legacy_client"] for row in rows if row["legacy_client"]), None)
        if username:
            actor = audit.Actor(username, "user", "api")
        elif legacy:
            actor = audit.Actor(legacy, "legacy", "api")
        elif token:
            raise PermissionError("Invalid token")
        else:
            actor = audit.Actor("Anonymous", "anonymous", "api")

        containers = {}
        for row in rows:
            if not (row["public"] or row["profile_count"] or row["legacy_client"]):
                continue
            name = row["container_name"]
            if name not in containers:
                containers[name] = {
                    "public": bool(row["public"]),
                    "upload": bool(row["can_upload"]),
                    "manage": bool(row["can_manage"]),
                    "resources": [],
                }
            if row["id"] is not None:
                containers[name]["resources"].append(_resource_metadata(row))
        for info in containers.values():
            info["folders"] = folder_paths(info["resources"])
        return actor, {"username": username, "containers": containers}

    def visible(self, container: str, token: str, resource_id: str | None = None) -> list[dict]:
        """Return readable metadata from one snapshot of credentials and permissions.

        A single-resource lookup includes the modification time for HTTP validators.

        Raise LookupError for an unknown container and PermissionError for an
        unauthenticated private request. An inaccessible resource is omitted.
        """
        _, resources = self.api_resources(container, token, resource_id)
        return resources

    def api_resources(self, container, token, resource_id=None, *, path=None, include_report=False):
        """Resolve a container listing, an exact relative path or a scoped or global ID."""
        with self._connect() as db:
            rows = self._visible_rows(db, _digest(token), container, resource_id, False, path,
                                      include_report=include_report)
        if not rows:
            raise LookupError("Resource or container not found")
        principal = rows[0]
        if not (principal["public"] or principal["username"] or principal["legacy_client"]):
            raise PermissionError("Authentication required")
        if principal["username"]:
            actor = audit.Actor(principal["username"], "user", "api")
        elif principal["legacy_client"]:
            actor = audit.Actor(principal["legacy_client"], "legacy", "api")
        else:
            actor = audit.Actor("Anonymous", "anonymous", "api")
        resources = []
        for row in rows:
            if row["id"] is None:
                continue
            metadata = _resource_metadata(row)
            if resource_id is not None or path is not None:
                metadata.update(modified=row["modified"], container=row["container"])
            resources.append(metadata)
        return actor, resources
