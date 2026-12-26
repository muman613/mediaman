"""Persist identities, profile permissions and immutable media in a database."""

import hashlib
import mimetypes
import os
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2.extras import DictCursor

_CHUNK_SIZE = 1024 * 1024
# Retain legacy grants for migration. A file grant must never expand to a whole container.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS containers (
    name TEXT PRIMARY KEY,
    public INTEGER NOT NULL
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
    size BIGINT NOT NULL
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
    digest BLOB UNIQUE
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
"""

# Combine rights across memberships, including containers that have no resources yet.
_PRINCIPAL = """
WITH principal AS (
    SELECT c.name, c.public, u.name AS username, g.client AS legacy_client,
           COUNT(permission.profile) AS profile_count,
           MAX(COALESCE(permission.can_upload, 0)) AS can_upload,
           MAX(COALESCE(permission.can_manage, 0)) AS can_manage
    FROM containers AS c
    LEFT JOIN users AS u ON u.digest = ?
    LEFT JOIN grants AS g ON g.container = c.name AND g.digest = ?
    LEFT JOIN memberships AS member ON member.username = u.name
    LEFT JOIN container_permissions AS permission
      ON permission.container = c.name AND permission.profile = member.profile
    WHERE (CAST(? AS TEXT) IS NULL OR c.name = ?)
    GROUP BY c.name, c.public, u.name, g.client
)
"""
# Keep the container row for empty results so the API can distinguish missing credentials.
_VISIBLE = _PRINCIPAL + """
SELECT p.public, p.username, p.legacy_client,
       media.modified, r.id, r.container, r.filename, r.media_type, r.size,
       creator.username AS creator, COALESCE(info.description, '') AS description,
       p.can_manage
FROM principal AS p
LEFT JOIN resources AS r ON r.container = p.name
    AND (CAST(? AS TEXT) IS NULL OR r.id = ?)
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
ORDER BY r.filename, r.id
"""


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
            if "resource_id" in columns:
                db.execute("INSERT INTO resource_media SELECT id, id FROM media_objects")
            elif not columns and self.backend == "sqlite":
                self._upgrade_files(db)
            if self.backend == "sqlite" and "resource_id" in columns:
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Invalid media catalog references.")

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
    def _connect(self, *, streaming=False):
        """Close each connection and commit or roll back each write as a unit."""
        if self.backend == "sqlite":
            with closing(sqlite3.connect(self.root / "catalog.sqlite3")) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                yield db
        else:
            with closing(psycopg2.connect(self.url)) as connection:
                with connection.cursor(cursor_factory=_PostgresCursor) as cursor:
                    if streaming:
                        # Avoid holding a transaction open during playback.
                        connection.autocommit = True
                        yield cursor
                    else:
                        with connection:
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
        while chunk := source.read(_CHUNK_SIZE):
            db.execute("INSERT INTO media_chunks VALUES (?, ?, ?)", (media_id, size, chunk))
            size += len(chunk)
        return size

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
            # Exclude concurrent imports and permission changes until the copy commits.
            db.execute("LOCK TABLE containers, users, profiles IN EXCLUSIVE MODE")
            for table in ("containers", "users", "profiles"):
                if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    raise ValueError("Migration requires an empty PostgreSQL catalog")
            for table in (
                "containers", "container_uploads", "users", "profiles", "grants", "resources",
                "memberships", "resource_creators", "resource_descriptions", "read_permissions",
                "manage_permissions", "container_permissions",
            ):
                if table in tables:
                    for row in old.execute(f"SELECT * FROM {table}"):
                        placeholders = ", ".join("?" for _ in row)
                        db.execute(f"INSERT INTO {table} VALUES ({placeholders})", row)
            if "media_objects" in tables:
                self._copy_media(old, db, shared="resource_media" in tables)
            else:
                for resource_id, size in old.execute("SELECT id, size FROM resources"):
                    self._import_legacy(db, self.root, resource_id, size)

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

    def create(self, container: str, public: bool = False) -> None:
        """Create a container with optional public read access."""
        with self._connect() as db:
            db.execute("INSERT INTO containers VALUES (?, ?)", (container, int(public)))

    def container_access(self, digest: bytes) -> dict[str, dict]:
        """Resolve all readable containers and their effective rights, including empty ones."""
        with self._connect() as db:
            rows = db.execute(
                _PRINCIPAL + """SELECT name, public, can_upload, can_manage FROM principal
                                WHERE public <> 0 OR profile_count > 0 ORDER BY name""",
                (digest, digest, None, None),
            )
            return {row["name"]: dict(row) for row in rows}

    def create_user(self, username: str) -> None:
        """Register a user whose credentials can be issued separately."""
        with self._connect() as db:
            db.execute("INSERT INTO users (name) VALUES (?)", (username,))

    def identify(self, digest: bytes) -> str | None:
        """Resolve a browser session against the user's current token digest."""
        with self._connect() as db:
            row = db.execute("SELECT name FROM users WHERE digest = ?", (digest,)).fetchone()
            return row[0] if row else None

    def directory(self) -> dict:
        """Return administrative lists without exposing stored credentials."""
        with self._connect() as db:
            users = {
                name: {"active": bool(active), "creator": bool(creator), "profiles": []}
                for name, active, creator in db.execute(
                    """SELECT name, digest IS NOT NULL,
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

    def delete_user(self, username: str) -> None:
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

    def issue_token(self, username: str) -> str:
        """Rotate the user's bearer token and return its plaintext once."""
        token = secrets.token_urlsafe(32)
        with self._connect() as db:
            result = db.execute(
                "UPDATE users SET digest = ? WHERE name = ?", (_digest(token), username)
            )
            if not result.rowcount:
                raise ValueError("Unknown user")
        return token

    def revoke_token(self, username: str) -> None:
        """Invalidate the user's token while retaining attribution and memberships."""
        with self._connect() as db:
            result = db.execute("UPDATE users SET digest = NULL WHERE name = ?", (username,))
            if not result.rowcount:
                raise ValueError("Unknown user")

    def create_profile(self, profile: str) -> None:
        """Register a profile with no initial resource permissions."""
        with self._connect() as db:
            db.execute("INSERT INTO profiles VALUES (?)", (profile,))

    def assign(self, username: str, profile: str) -> None:
        """Give a user the container permissions of a profile."""
        with self._connect() as db:
            db.execute("INSERT INTO memberships VALUES (?, ?)", (username, profile))

    def unassign(self, username: str, profile: str) -> None:
        """Remove one profile from a user."""
        with self._connect() as db:
            result = db.execute(
                "DELETE FROM memberships WHERE username = ? AND profile = ?", (username, profile)
            )
            if not result.rowcount:
                raise ValueError("No such membership")

    def allow(
        self, container: str, profile: str, *, upload: bool = False, manage: bool = False
    ) -> None:
        """Grant container read access and optional upload and management rights."""
        with self._connect() as db:
            db.execute(
                """INSERT INTO container_permissions VALUES (?, ?, ?, ?)
                   ON CONFLICT (container, profile) DO UPDATE SET
                   can_upload = excluded.can_upload, can_manage = excluded.can_manage""",
                (container, profile, int(upload), int(manage)),
            )

    def deny(self, container: str, profile: str) -> None:
        """Withdraw one profile's access to a container."""
        with self._connect() as db:
            result = db.execute(
                "DELETE FROM container_permissions WHERE container = ? AND profile = ?",
                (container, profile),
            )
            if not result.rowcount:
                raise ValueError("No such container permission")

    def permissions(self, container: str) -> dict:
        """Report container visibility and the rights and members of each assigned profile."""
        directory = self.directory()
        if container not in directory["containers"]:
            raise ValueError("Unknown container")
        with self._connect() as db:
            clients = db.execute(
                "SELECT client FROM grants WHERE container = ? ORDER BY client", (container,)
            ).fetchall()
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

    def add(self, container: str, source: Path, creator: str, description: str = "") -> str:
        """Import a file with its creator and optional description."""
        if not source.is_file():
            raise ValueError("Expected a regular file")
        with source.open("rb") as incoming:
            modified = int(os.fstat(incoming.fileno()).st_mtime)
            return self.import_media(
                container, source.name, incoming, creator, modified, description=description
            )

    def import_media(
        self, container, filename, incoming, creator, modified=None, *, description: str = ""
    ) -> str:
        """Import an uploaded stream, attribution and description in one transaction."""
        with self._connect() as db:
            return self._save_media(db, container, filename, incoming, creator, description, modified)

    def user_upload(
        self, container: str, filename: str, incoming, digest: bytes, *, description: str = ""
    ) -> str:
        """Authorize a user and attribute the upload within the same write transaction."""
        with self._connect() as db:
            # Serialize policy changes with the upload on both database backends.
            if self.backend == "sqlite":
                db.execute("BEGIN IMMEDIATE")
            creator = self._require_permission(db, container, digest, upload=True)
            return self._save_media(db, container, filename, incoming, creator, description)

    def _require_permission(self, db, container, digest, *, upload):
        """Lock the membership and grant authorizing a write until the transaction commits."""
        right = "can_upload" if upload else "can_manage"
        query = f"""SELECT u.name FROM users AS u
                    JOIN memberships AS member ON member.username = u.name
                    JOIN container_permissions AS permission ON permission.profile = member.profile
                    WHERE u.digest = ? AND permission.container = ? AND permission.{right} <> 0"""
        if self.backend == "postgresql":
            query += " FOR SHARE"
        row = db.execute(query, (digest, container)).fetchone()
        if not row:
            raise PermissionError("Insufficient container permissions.")
        return row[0]

    def _save_media(self, db, container, filename, incoming, creator, description, modified=None):
        if (not filename.isprintable() or filename in (".", "..")
                or "/" in filename or "\\" in filename):
            raise ValueError("Choose a printable filename without a path.")
        media_type, encoding = mimetypes.guess_type(filename)
        if not media_type and filename.lower().endswith(".webp"):
            media_type = "image/webp"
        if encoding or not media_type:
            media_type = "application/octet-stream"
        resource_id = uuid4().hex
        db.execute(
            "INSERT INTO resources VALUES (?, ?, ?, ?, ?)",
            (resource_id, container, filename, media_type, 0),
        )
        db.execute("INSERT INTO resource_creators VALUES (?, ?)", (resource_id, creator))
        if description:
            self._set_description(db, resource_id, description)
        if modified is None:
            modified = int(time.time())
        size = self._write_chunks(db, resource_id, incoming, modified)
        db.execute("UPDATE resources SET size = ? WHERE id = ?", (size, resource_id))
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

    def _lock_resource(self, db, resource_id, digest):
        """Serialize changes and check the current user's rights in the write transaction."""
        if self.backend == "sqlite":
            db.execute("BEGIN IMMEDIATE")
        query = """SELECT r.container, link.media_id FROM resources AS r
                   JOIN resource_media AS link ON link.resource_id = r.id WHERE r.id = ?"""
        if self.backend == "postgresql":
            query += " FOR UPDATE"
        resource = db.execute(query, (resource_id,)).fetchone()
        if not resource:
            raise ValueError("Resource no longer exists.")
        if digest is not None:
            self._require_permission(db, resource["container"], digest, upload=False)
        return resource

    def transfer_resource(
        self, resource_id: str, container: str, *, copy: bool, digest: bytes | None = None
    ) -> str:
        """Move a resource or create an independent reference to the same media."""
        with self._connect() as db:
            resource = self._lock_resource(db, resource_id, digest)
            if container == resource["container"]:
                raise ValueError("Choose a different container.")
            if digest is not None:
                self._require_permission(db, container, digest, upload=True)
            elif not db.execute("SELECT 1 FROM containers WHERE name = ?", (container,)).fetchone():
                raise ValueError("Unknown container.")
            if not copy:
                db.execute("UPDATE resources SET container = ? WHERE id = ?", (container, resource_id))
                return resource_id

            new_id = uuid4().hex
            db.execute(
                """INSERT INTO resources (id, container, filename, media_type, size)
                   SELECT ?, ?, filename, media_type, size FROM resources WHERE id = ?""",
                (new_id, container, resource_id),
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
            return new_id

    def edit_description(
        self, resource_id: str, description: str, *, digest: bytes | None = None
    ) -> None:
        """Change or clear a description. A missing digest denotes a trusted administrator."""
        with self._connect() as db:
            self._lock_resource(db, resource_id, digest)
            self._set_description(db, resource_id, description)

    def delete_resource(self, resource_id: str, *, digest: bytes | None = None) -> None:
        """Remove the resource and reclaim media only after its last reference is gone."""
        with self._connect() as db:
            media_id = self._lock_resource(db, resource_id, digest)["media_id"]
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

    def video_poster(self, resource_id: str) -> bytes | None:
        """Read a cached poster, including an empty result for an undecodable video."""
        with self._connect() as db:
            row = db.execute(
                "SELECT jpeg FROM video_posters WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            return bytes(row[0]) if row else None

    def cache_video_poster(self, resource_id: str, jpeg: bytes) -> None:
        """Cache the first result unless the resource was deleted during extraction."""
        with self._connect() as db:
            db.execute(
                "INSERT INTO video_posters (resource_id, jpeg) "
                "SELECT id, ? FROM resources WHERE id = ? "
                "ON CONFLICT (resource_id) DO NOTHING",
                (jpeg, resource_id),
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

    def browse(self, digest: bytes, *, admin: bool, resource_id: str | None = None) -> list[dict]:
        """Read browser metadata across containers using the API's visibility rules."""
        with self._connect() as db:
            rows = self._visible_rows(db, digest, None, resource_id, admin)
        return [dict(row) for row in rows if row["id"] is not None]

    def _visible_rows(self, db, digest, container, resource_id, admin):
        params = (digest, digest, container, container, resource_id, resource_id, int(admin))
        return db.execute(_VISIBLE, params).fetchall()

    def visible(self, container: str, token: str, resource_id: str | None = None) -> list[dict]:
        """Return readable metadata from one snapshot of credentials and permissions.

        A single-resource lookup includes the modification time for HTTP validators.

        Raise LookupError for an unknown container and PermissionError for an
        unauthenticated private request. An inaccessible resource is omitted.
        """
        with self._connect() as db:
            rows = self._visible_rows(db, _digest(token), container, resource_id, False)
        if not rows:
            raise LookupError("Container not found")
        principal = rows[0]
        if not (principal["public"] or principal["username"] or principal["legacy_client"]):
            raise PermissionError("Authentication required")
        fields = ("id", "filename", "media_type", "size", "creator", "description")
        if resource_id is not None:
            fields += ("modified",)
        return [{key: row[key] for key in fields} for row in rows if row["id"] is not None]
