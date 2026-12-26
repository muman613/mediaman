"""Exercise MediaMan administration and HTTP access using temporary storage."""

import hashlib
from io import BytesIO
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from uuid import uuid4

import psycopg2
import pytest
from click.testing import CliRunner

from mediaman.api import create_app
from mediaman.cli import _commands
from mediaman.store import Store

_TEST_URL = os.getenv("MEDIAMAN_TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def sqlite_backend(monkeypatch):
    """Keep tests independent of the operator's database configuration."""
    monkeypatch.setenv("MEDIAMAN_BACKEND", "sqlite")
    monkeypatch.delenv("MEDIAMAN_DATABASE_URL", raising=False)


@pytest.fixture
def postgres(monkeypatch):
    """Isolate each PostgreSQL case in a fresh schema in the test database."""
    if not _TEST_URL:
        pytest.skip("Set MEDIAMAN_TEST_DATABASE_URL to run PostgreSQL tests")
    schema = "mediaman_test_" + uuid4().hex
    with closing(psycopg2.connect(_TEST_URL)) as connection:
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
            try:
                monkeypatch.delenv("MEDIAMAN_BACKEND")
                monkeypatch.setenv("MEDIAMAN_DATABASE_URL", _TEST_URL)
                monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema}")
                with closing(psycopg2.connect(_TEST_URL)) as test_connection:
                    with test_connection.cursor() as check:
                        check.execute("SELECT current_schema()")
                        assert check.fetchone()[0] == schema
                yield
            finally:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture(params=["sqlite", "postgresql"] if _TEST_URL else ["sqlite"])
def backend(request):
    """Exercise the same CLI and HTTP behavior on each available backend."""
    if request.param == "postgresql":
        request.getfixturevalue("postgres")


def _run(root, *args):
    result = CliRunner().invoke(_commands, ["--data-dir", str(root), *args])
    assert result.exit_code == 0, result.exception
    return result.output.strip()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _web_login(client, token):
    client.get("/login")
    with client.session_transaction() as session:
        csrf = session["csrf"]
    response = client.post("/login", data={"csrf": csrf, "token": token})
    assert response.status_code == 303
    with client.session_transaction() as session:
        return session["csrf"]


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg"
)
def test_video_poster(tmp_path, backend, monkeypatch):
    """Check midpoint selection, lazy display, caching and live access checks."""
    video = subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        r"color=red:s=64x48:d=4:r=2,drawbox=color=blue:t=fill:enable=between(t\,2\,2.5)",
        "-c:v", "mpeg4", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1",
    ])
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    store.create_user("bob")
    store.create_profile("reviewers")
    store.assign("bob", "reviewers")
    resource_id = store.import_media("library", "clip.mp4", BytesIO(video), "alice")
    poster = f"/media/{resource_id}/poster"
    reader = create_app(store).test_client()
    assert reader.get(poster).status_code == 401
    _web_login(reader, store.issue_token("bob"))
    assert reader.get(poster).status_code == 404
    store.allow("library", "reviewers")
    assert f'loading="lazy" src="{poster}"'.encode() in reader.get("/").data
    detail = reader.get(f"/resources/{resource_id}").data
    assert f'preload="none" poster="{poster}"'.encode() in detail
    response = reader.get(poster)
    assert response.mimetype == "image/jpeg"
    assert response.cache_control.no_store
    # Only the two frames at the midpoint are blue.
    pixel = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", "pipe:0", "-vf", "scale=1:1",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
    ], input=response.data)
    assert pixel[2] > 200 and pixel[0] < 50
    with monkeypatch.context() as cache_check:
        cache_check.setattr(store, "stream", pytest.fail)
        assert reader.get(poster).data == response.data
    store.deny("library", "reviewers")
    assert reader.get(poster).status_code == 404
    store.delete_resource(resource_id)
    assert store.video_poster(resource_id) is None

    store.allow("library", "reviewers")
    invalid = store.import_media("library", "broken.mp4", BytesIO(b"invalid"), "bob")
    assert reader.get(f"/media/{invalid}/poster").status_code == 404
    assert reader.get(f"/media/{invalid}").data == b"invalid"


def test_web_permissions(tmp_path, backend):
    """Check browser roles, cross-site form protection and live credential revocation."""
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    store.create_user("bob")
    store.create_profile("reviewers")
    store.assign("bob", "reviewers")
    token = store.issue_token("bob")
    resource_id = store.import_media("library", "draft.txt", BytesIO(b"private"), "alice")
    app = create_app(store, admin_key="test-admin")
    reader = app.test_client()
    media = f"/media/{resource_id}"
    assert reader.get("/users").status_code == 302
    assert reader.get(media).status_code == 401
    csrf = _web_login(reader, token)
    assert reader.get("/users").status_code == 403
    assert reader.post("/users", data={"csrf": csrf, "username": "eve"}).status_code == 403
    assert reader.post(f"/resources/{resource_id}/delete", data={"csrf": csrf}).status_code == 403
    assert b"draft.txt" not in reader.get("/").data
    assert reader.get(media).status_code == 404
    assert reader.get(f"/resources/{resource_id}").status_code == 404

    operator = app.test_client()
    csrf = _web_login(operator, "test-admin")
    path = "/containers/library/permissions"
    assert operator.post(path, data={"profile": "reviewers"}).status_code == 403
    assert operator.post(path, data={"profile": "reviewers", "csrf": csrf}).status_code == 303
    assert b"draft.txt" in reader.get("/").data
    assert reader.get(media, headers={"Range": "bytes=0-2"}).data == b"pri"
    assert reader.get("/v1/containers/library/resources").status_code == 401
    assert operator.post("/users/alice/delete", data={"csrf": csrf}).status_code == 400
    assert store.browse(b"", admin=True, resource_id=resource_id)[0]["creator"] == "alice"
    assert operator.post(path, data={
        "profile": "reviewers", "csrf": csrf, "remove": "1"
    }).status_code == 303
    assert reader.head(media).status_code == 404
    store.revoke_token("bob")
    assert reader.get(media).status_code == 401
    assert operator.post("/users/bob/delete", data={"csrf": csrf}).status_code == 303
    assert "bob" not in store.directory()["users"]


def test_resource_management(tmp_path, backend):
    """Check container profile rights, including changes during a browser session."""
    store = Store(tmp_path)
    store.create("library", public=True)
    store.create_user("alice")
    store.create_user("bob")
    store.create_profile("editors")
    store.assign("bob", "editors")
    resource_id = store.import_media("library", "photo.png", BytesIO(b"image"), "alice")
    detail = f"/resources/{resource_id}"
    app = create_app(store, admin_key="test-admin")
    admin = app.test_client()
    creator = app.test_client()
    editor = app.test_client()
    admin_csrf = _web_login(admin, "test-admin")
    creator_csrf = _web_login(creator, store.issue_token("alice"))
    editor_csrf = _web_login(editor, store.issue_token("bob"))
    grant = {"csrf": admin_csrf, "profile": "editors"}
    edit = {"csrf": editor_csrf, "description": "Sunset", "creator": "bob"}
    assert b"Edit description" not in creator.get(detail).data
    assert creator.post(detail + "/description", data={
        "csrf": creator_csrf, "description": "Original"
    }).status_code == 403
    assert b"Delete resource" not in editor.get(detail).data
    assert editor.post(detail + "/delete", data=edit).status_code == 403
    assert admin.post("/containers/library/permissions", data=grant).status_code == 303
    assert editor.post(detail + "/description", data=edit).status_code == 403
    assert editor.post("/containers/library/permissions", data={
        "csrf": editor_csrf, "profile": "editors", "manage": "1"
    }).status_code == 403
    assert admin.post("/containers/library/permissions", data={**grant, "manage": "1"}).status_code == 303
    assert store.permissions("library")["profiles"]["editors"]["manage"]
    assert b"Delete resource" in editor.get(detail).data
    assert editor.post(detail + "/description", data={"description": "No CSRF"}).status_code == 403
    assert editor.post(detail + "/description", data=edit).status_code == 303
    assert b'alt="Sunset"' in creator.get(detail).data
    assert store.browse(b"", admin=True, resource_id=resource_id)[0]["creator"] == "alice"
    assert admin.post("/containers/library/permissions", data={**grant, "manage": "0"}).status_code == 303
    assert editor.post(detail + "/delete", data=edit).status_code == 403
    assert editor.post(detail + "/description", data=edit).status_code == 403
    _run(tmp_path, "allow", "library", "editors", "--manage")
    assert editor.post(detail + "/description", data={**edit, "description": ""}).status_code == 303
    assert b'alt="photo.png"' in creator.get(detail).data
    store.unassign("bob", "editors")
    assert editor.post(detail + "/delete", data=edit).status_code == 403
    store.assign("bob", "editors")
    assert editor.post(detail + "/delete", data=edit).status_code == 303
    assert creator.get(detail).status_code == 404
    assert admin.get(f"/media/{resource_id}").status_code == 404


def test_resource_transfer(tmp_path, backend):
    """Check source permissions, destination policy and shared media lifetime."""
    store = Store(tmp_path)
    store.create("library")
    store.create("inbox")
    store.create("public", public=True)
    store.create_user("alice")
    store.create_user("bob")
    store.create_profile("editors")
    store.assign("bob", "editors")
    store.create_profile("contributors")
    store.assign("bob", "contributors")
    data = b"a" * (1024 * 1024) + b"tail"
    original = store.import_media(
        "library", "photo.jpg", BytesIO(data), "alice", description="Sunset", modified=42
    )
    store.allow("library", "editors")
    store.allow("inbox", "contributors", upload=True)
    app = create_app(store, admin_key="test-admin")
    user = app.test_client()
    admin = app.test_client()
    csrf = _web_login(user, store.issue_token("bob"))
    admin_csrf = _web_login(admin, "test-admin")
    detail = f"/resources/{original}"
    path = detail + "/transfer"
    form = {"csrf": csrf, "container": "inbox", "action": "copy"}
    assert user.post(path, data=form).status_code == 403
    store.allow("library", "editors", manage=True)
    page = user.get(detail).data
    assert b"Move or copy" in page and b'value="inbox"' in page
    assert b'value="public"' not in page and b'value="library"' not in page
    assert b'value="public"' in admin.get(detail).data
    for action in ("move", "copy"):
        assert user.post(path, data={
            **form, "action": action, "container": "public"
        }).status_code == 403
    store.allow("inbox", "contributors")
    assert user.post(path, data=form).status_code == 403
    store.allow("inbox", "contributors", upload=True)
    assert user.post(path, data={**form, "csrf": ""}).status_code == 403
    assert user.post(path, data={**form, "container": "library"}).status_code == 400
    result = user.post(path, data=form)
    assert result.status_code == 303
    copied = result.location.rsplit("/", 1)[-1]
    assert copied != original
    assert b"Edit description" not in user.get(result.location).data
    assert b"<dt>Creator</dt><dd>alice</dd>" in user.get(result.location).data
    assert b"Sunset" in user.get(result.location).data
    store.edit_description(copied, "Copy")
    assert b"Sunset" in user.get(detail).data
    assert user.post(path, data={**form, "action": "move"}).location == detail
    assert b"Edit description" not in user.get(detail).data
    assert user.post(path, data={**form, "container": "library"}).status_code == 403
    assert user.get(f"/v1/containers/library/resources/{original}").status_code == 401
    store.unassign("bob", "contributors")
    assert user.get(detail).status_code == 404
    assert user.get(result.location).status_code == 404
    store.assign("bob", "contributors")
    assert admin.post(path, data={
        "csrf": admin_csrf, "container": "public", "action": "move"
    }).location == detail
    assert store.browse(b"", admin=True, resource_id=original)[0]["creator"] == "alice"
    assert user.get(f"/v1/containers/public/resources/{original}").data == data
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM media_objects").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM media_chunks").fetchone()[0] == 2
    store.delete_resource(original)
    response = user.get(f"/media/{copied}", headers={"Range": "bytes=1048575-1048578"})
    assert response.data == b"atai"
    store.delete_resource(copied)
    with store._connect() as db:
        for table in ("resource_media", "media_objects", "media_chunks"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_user_uploads(tmp_path, backend):
    """Only enabled containers accept user uploads, with server-controlled attribution."""
    store = Store(tmp_path)
    store.create("locked", public=True)
    store.create("inbox")
    store.create_user("alice")
    store.create_user("bob")
    token = store.issue_token("alice")
    other = store.issue_token("bob")
    app = create_app(store, admin_key="test-admin")
    user = app.test_client()
    admin = app.test_client()
    csrf = _web_login(user, token)
    admin_csrf = _web_login(admin, "test-admin")
    store.create_profile("uploaders")
    store.assign("alice", "uploaders")
    path = "/containers/inbox/permissions"
    api = "/v1/containers/inbox/resources"

    def upload_data(container="inbox"):
        return {
            "file": (BytesIO(b"hello"), "note.txt"),
            "description": "A greeting",
            "container": container, "creator": "bob", "csrf": csrf,
        }

    assert b"Upload resource" not in user.get("/").data
    assert user.post("/resources", data=upload_data()).status_code == 403
    grant = {"profile": "uploaders", "upload": "1"}
    assert user.post(path, data={"csrf": csrf, **grant}).status_code == 403
    assert admin.post(path, data={"csrf": admin_csrf, **grant}).status_code == 303
    assert b'name="upload" value="1" checked' in admin.get("/containers").data
    page = user.get("/").data
    assert b"Upload resource" in page and b"inbox" in page
    assert b'<textarea name="description"' in page
    assert b'value="locked"' not in page and b'name="creator"' not in page
    assert user.post("/resources", data=upload_data("locked")).status_code == 403
    result = user.post("/resources", data=upload_data())
    assert result.status_code == 303
    assert b'<dd class="description">A greeting</dd>' in user.get(result.location).data
    assert b"<dt>Creator</dt><dd>alice</dd>" in user.get(result.location).data
    assert user.post(api, data=upload_data()).status_code == 401
    assert user.post(api, headers=_bearer("test-admin"), data=upload_data()).status_code == 401
    assert user.post(api, headers=_bearer(token)).status_code == 400
    result = user.post(api, headers=_bearer(token), data={
        **upload_data(), "description": "  Bonjour, Montréal!\nSecond line.  ",
    })
    assert result.status_code == 201
    assert result.location == f"{api}/{result.json['id']}"
    assert user.get(result.location, headers=_bearer(token)).data == b"hello"
    assert user.get(result.location, headers=_bearer(other)).status_code == 404
    assert store.visible("inbox", token, result.json["id"])[0]["creator"] == "alice"
    assert admin.post(path, data={"csrf": admin_csrf, "profile": "uploaders"}).status_code == 303
    assert user.post(api, headers=_bearer(token), data=upload_data()).status_code == 403
    assert user.post("/resources", data=upload_data()).status_code == 403
    resources = user.get(api, headers=_bearer(token)).json["resources"]
    assert len(resources) == 2
    descriptions = {item["id"]: item["description"] for item in resources}
    assert descriptions[result.json["id"]] == "Bonjour, Montréal!\nSecond line."
    assert user.get(api, headers=_bearer(other)).json["resources"] == []
    _run(tmp_path, "allow", "inbox", "uploaders", "--upload")
    store.revoke_token("alice")
    assert user.post(api, headers=_bearer(token), data=upload_data()).status_code == 401
    assert user.post("/resources", data=upload_data()).status_code == 401


def test_web_upload_and_delete(tmp_path, backend):
    """Verify upload attribution, safe text preview, download and transactional removal."""
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    client = create_app(store, admin_key="test-admin").test_client()
    csrf = _web_login(client, "test-admin")
    payload = b"<script>alert(1)</script>"
    result = client.post("/resources", data={
        "csrf": csrf, "creator": "alice", "container": "library",
        "description": "Example <script> & text",
        "file": (BytesIO(payload), "example.html"),
    })
    assert result.status_code == 303
    assert b"Example &lt;script&gt; &amp; text" in client.get(result.location).data
    resource_id = result.location.rsplit("/", 1)[-1]
    assert store.browse(b"", admin=True, resource_id=resource_id)[0]["creator"] == "alice"
    media = f"/media/{resource_id}"
    preview = client.get(media)
    assert preview.mimetype == "text/plain"
    assert preview.data == payload
    assert client.get(media + "?download=1").headers["Content-Disposition"].startswith("attachment")
    assert client.post(result.location + "/delete", data={"csrf": csrf}).status_code == 303
    assert client.get(media).status_code == 404
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM media_chunks").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM resource_descriptions").fetchone()[0] == 0


def test_private_container(tmp_path, backend):
    """Require the correct grant for metadata, content, HEAD and byte ranges."""
    client = create_app(tmp_path).test_client()
    _run(tmp_path, "create", "private")
    for username in ("author", "reader", "outsider"):
        _run(tmp_path, "user-add", username)
    _run(tmp_path, "profile-add", "reviewers")
    _run(tmp_path, "assign", "reader", "reviewers")
    source = tmp_path / "notes.txt"
    source.write_text("confidential")
    resource_id = _run(
        tmp_path, "add", "private", str(source), "--creator", "author",
        "--description", "Notes for review",
    )
    _run(tmp_path, "allow", "private", "reviewers")
    token = _run(tmp_path, "token", "reader")
    other = _run(tmp_path, "token", "outsider")
    base = "/v1/containers/private/resources"
    url = f"{base}/{resource_id}"

    for headers in [{}, _bearer("unknown"), {"Authorization": f"Basic {token}"}]:
        assert client.get(base, headers=headers).status_code == 401
        denied = client.get(url, headers={**headers, "Range": "bytes=0-3"})
        assert denied.status_code == 401
        assert denied.headers["WWW-Authenticate"].startswith("Bearer")
        assert client.head(url, headers=headers).status_code == 401

    headers = _bearer(token)
    assert client.get(base, headers=headers).json == {
        "resources": [
            {"id": resource_id, "filename": "notes.txt", "media_type": "text/plain",
             "size": 12, "creator": "author", "description": "Notes for review"}
        ]
    }
    assert client.get(url, headers=headers).data == b"confidential"
    assert client.get(base, headers=_bearer(other)).json == {"resources": []}
    assert client.get(url, headers=_bearer(other)).status_code == 404
    assert client.head(url, headers=_bearer(other)).status_code == 404
    assert client.get(url, headers={**_bearer(other), "Range": "bytes=0-3"}).status_code == 404
    author = _bearer(_run(tmp_path, "token", "author"))
    assert client.get(url, headers=author).status_code == 404
    assert json.loads(_run(tmp_path, "permissions", "private")) == {
        "public": False, "legacy_clients": [],
        "profiles": {"reviewers": {"members": ["reader"], "upload": False, "manage": False}},
    }

    replacement = _run(tmp_path, "token", "reader")
    assert client.get(url, headers=headers).status_code == 401
    assert client.get(url, headers=_bearer(replacement)).status_code == 200
    _run(tmp_path, "revoke-token", "reader")
    assert client.get(url, headers=_bearer(replacement)).status_code == 401


def test_public_streaming(tmp_path, backend):
    """Verify anonymous access, byte ranges, HEAD and conditional requests."""
    client = create_app(tmp_path).test_client()
    assert client.get("/health").json == {"status": "ok"}
    _run(tmp_path, "create", "clips", "--public")
    _run(tmp_path, "user-add", "author")
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"0123456789")
    resource_id = _run(tmp_path, "add", "clips", str(source), "--creator", "author")
    source.unlink()
    url = f"/v1/containers/clips/resources/{resource_id}"

    head = client.head(url)
    assert head.content_length == 10
    assert head.mimetype == "video/mp4"
    assert head.data == b""
    assert client.get(url, headers={"If-None-Match": head.headers["ETag"]}).status_code == 304
    part = client.get(url, headers={"Range": "bytes=3-6"})
    assert part.status_code == 206
    assert part.headers["Content-Range"] == "bytes 3-6/10"
    assert part.data == b"3456"
    invalid = client.get(url, headers={"Range": "bytes=20-"})
    assert invalid.status_code == 416
    assert invalid.headers["Content-Range"] == "bytes */10"


def test_failed_import(tmp_path, backend):
    """A missing container or creator must leave no orphaned payload or metadata."""
    source = tmp_path / "document.pdf"
    source.write_bytes(b"example")
    _run(tmp_path, "create", "library")
    _run(tmp_path, "user-add", "author")
    for container, creator in [("missing", "author"), ("library", "missing")]:
        result = CliRunner().invoke(
            _commands, ["--data-dir", str(tmp_path), "add", container, str(source),
                        "--creator", creator]
        )
        assert result.exit_code != 0
    assert not (tmp_path / "files").exists()
    with Store(tmp_path)._connect() as db:
        for table in ("resources", "media_objects", "media_chunks"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_profile_changes(tmp_path, backend):
    """Overlapping grants apply immediately without issuing new credentials."""
    client = create_app(tmp_path).test_client()
    _run(tmp_path, "create", "library")
    _run(tmp_path, "user-add", "author")
    _run(tmp_path, "user-add", "reader")
    source = tmp_path / "document.pdf"
    source.write_bytes(b"example")
    resource_id = _run(tmp_path, "add", "library", str(source), "--creator", "author")
    base = "/v1/containers/library/resources"
    url = f"{base}/{resource_id}"
    token = _run(tmp_path, "token", "reader")
    headers = _bearer(token)
    assert client.get(url, headers=headers).status_code == 404
    for profile in ("reviewers", "editors"):
        _run(tmp_path, "profile-add", profile)
        _run(tmp_path, "assign", "reader", profile)
    _run(tmp_path, "allow", "library", "reviewers", "--upload")
    _run(tmp_path, "allow", "library", "editors", "--manage")
    digest = hashlib.sha256(token.encode()).digest()
    rights = Store(tmp_path).container_access(digest)["library"]
    assert rights["can_upload"] and rights["can_manage"]
    assert len(client.get(base, headers=headers).json["resources"]) == 1
    _run(tmp_path, "unassign", "reader", "reviewers")
    rights = Store(tmp_path).container_access(digest)["library"]
    assert not rights["can_upload"] and rights["can_manage"]
    assert client.get(url, headers=headers).status_code == 200
    _run(tmp_path, "deny", "library", "editors")
    assert client.get(url, headers=headers).status_code == 404
    assert client.get(base, headers=headers).json == {"resources": []}
    _run(tmp_path, "assign", "reader", "reviewers")
    assert client.get(url, headers=headers).status_code == 200


def _legacy_catalog(tmp_path):
    with closing(sqlite3.connect(tmp_path / "catalog.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE containers (name TEXT PRIMARY KEY, public INTEGER NOT NULL);
            CREATE TABLE grants (container TEXT, client TEXT, digest BLOB,
                                 PRIMARY KEY (container, client));
            CREATE TABLE resources (id TEXT PRIMARY KEY, container TEXT, filename TEXT,
                                    media_type TEXT, size INTEGER);
            INSERT INTO containers VALUES ('library', 0);
            INSERT INTO resources VALUES ('old', 'library', 'old.txt', 'text/plain', 3);
        """)
        db.execute("INSERT INTO grants VALUES ('library', 'app', ?)",
                   (hashlib.sha256(b"legacy").digest(),))
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "old").write_bytes(b"old")


def test_legacy_catalog(tmp_path):
    """Old application tokens retain access only to pre-upgrade resources."""
    _legacy_catalog(tmp_path)
    create_app(tmp_path)
    assert Store(tmp_path).container_access(b"") == {}
    (tmp_path / "files" / "old").unlink()
    client = create_app(tmp_path).test_client()
    base = "/v1/containers/library/resources"
    headers = _bearer("legacy")
    assert client.get(f"{base}/old", headers=headers).data == b"old"
    assert json.loads(_run(tmp_path, "permissions", "library"))["legacy_clients"] == ["app"]
    _run(tmp_path, "user-add", "author")
    source = tmp_path / "new.txt"
    source.write_bytes(b"new")
    new = _run(tmp_path, "add", "library", str(source), "--creator", "author")
    assert client.get(f"{base}/{new}", headers=headers).status_code == 404
    resources = client.get(base, headers=headers).json["resources"]
    assert [item["id"] for item in resources] == ["old"]
    assert resources[0]["description"] == ""
    _run(tmp_path, "revoke", "library", "app")
    assert client.get(f"{base}/old", headers=headers).status_code == 401


def test_upgrade_media_objects(tmp_path, backend):
    """Upgrade the previous catalog without expanding old grants or duplicating bytes."""
    store = Store(tmp_path)
    store.create("library")
    store.create("archive", public=True)
    store.create_user("alice")
    store.create_profile("readers")
    store.assign("alice", "readers")
    token = store.issue_token("alice")
    with store._connect() as db:
        # Recreate the former one-to-one media layout in the isolated test catalog.
        for table in ("media_chunks", "resource_media", "media_objects", "container_permissions"):
            db.execute(f"DROP TABLE {table}")
        db.execute("""CREATE TABLE media_objects (
                      resource_id TEXT PRIMARY KEY REFERENCES resources(id), modified BIGINT NOT NULL)""")
        data_type = "BLOB" if store.backend == "sqlite" else "BYTEA"
        db.execute(f"""CREATE TABLE media_chunks (
                       resource_id TEXT REFERENCES media_objects(resource_id), position BIGINT,
                       data {data_type}, PRIMARY KEY (resource_id, position))""")
        db.execute("INSERT INTO resources VALUES ('old', 'library', 'old.txt', 'text/plain', 3)")
        db.execute("INSERT INTO media_objects VALUES ('old', 123)")
        db.execute("INSERT INTO media_chunks VALUES ('old', 0, ?)", (b"old",))
        db.execute("INSERT INTO resource_creators VALUES ('old', 'alice')")
        db.execute("INSERT INTO read_permissions VALUES ('old', 'readers')")
        db.execute("INSERT INTO manage_permissions VALUES ('old', 'readers')")
        db.execute("INSERT INTO container_uploads VALUES ('library')")
    store = Store(tmp_path)
    assert store.visible("library", token) == []
    digest = hashlib.sha256(token.encode()).digest()
    with pytest.raises(PermissionError):
        store.user_upload("library", "note.txt", BytesIO(b"note"), digest)
    with pytest.raises(PermissionError):
        store.edit_description("old", "Updated", digest=digest)
    copied = _run(tmp_path, "copy", "old", "archive")
    assert _run(tmp_path, "move", "old", "archive") == "old"
    store.delete_resource("old")
    assert store.visible("archive", "", copied)[0]["modified"] == 123
    assert b"".join(store.stream(copied, 0, 3)) == b"old"
    store.delete_resource(copied)


def test_chunked_media(tmp_path, backend):
    """Read across a chunk boundary and preserve empty files and validators."""
    store = Store(tmp_path)
    store.create("clips", public=True)
    store.create_user("author")
    source = tmp_path / "clip.mp4"
    data = b"a" * (1024 * 1024 - 2) + b"0123456789"
    source.write_bytes(data)
    resource_id = store.add("clips", source, "author")
    source.write_bytes(b"")
    empty = store.add("clips", source, "author")
    source.unlink()
    assert not (tmp_path / "files").exists()
    client = create_app(tmp_path).test_client()
    base = "/v1/containers/clips/resources/"
    url = base + resource_id
    response = client.get(url)
    assert response.data == data
    conditional = client.get(url, headers={"If-Modified-Since": response.headers["Last-Modified"]})
    assert conditional.status_code == 304
    mismatch = client.get(url, headers={"If-Match": '"other"'})
    assert mismatch.status_code == 412
    assert mismatch.content_length == 0
    part = client.get(url, headers={"Range": "bytes=1048574-1048579"})
    assert part.status_code == 206
    assert part.data == b"012345"
    assert client.get(url, headers={"Range": "bytes=-4"}).data == b"6789"
    assert client.get(url, headers={"Range": "bytes=3-5", "If-Range": '"other"'}).data == data
    assert client.get(base + empty).data == b""
    assert client.head(base + empty).content_length == 0


def test_migrate_sqlite(tmp_path, postgres):
    """Preserve private access and bytes and reject a second migration."""
    source = Store(tmp_path, "sqlite")
    source.create("library")
    source.create("archive", public=True)
    source.create_user("alice")
    source.create_user("bob")
    source.create_profile("readers")
    source.assign("bob", "readers")
    token = source.issue_token("bob")
    path = tmp_path / "document.txt"
    path.write_bytes(b"secret")
    resource_id = source.add("library", path, "alice", description="Private document")
    source.allow("library", "readers", manage=True, upload=True)
    copied = source.transfer_resource(resource_id, "archive", copy=True)
    path.unlink()
    _run(tmp_path, "migrate-sqlite")
    digest = hashlib.sha256(token.encode()).digest()
    assert Store(tmp_path).container_access(digest)["library"]["can_upload"]
    client = create_app(tmp_path).test_client()
    url = f"/v1/containers/library/resources/{resource_id}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=_bearer(token)).data == b"secret"
    assert client.get(f"/v1/containers/archive/resources/{copied}").data == b"secret"
    with Store(tmp_path)._connect() as db:
        assert db.execute("SELECT count(*) FROM media_objects").fetchone()[0] == 1
    assert Store(tmp_path).visible("library", token)[0]["description"] == "Private document"
    assert Store(tmp_path).permissions("library") == source.permissions("library")
    with pytest.raises(ValueError, match="empty"):
        Store(tmp_path).migrate_sqlite()


def test_migrate_legacy_catalog(tmp_path, postgres):
    """A failed legacy migration rolls back cleanly and can be retried."""
    _legacy_catalog(tmp_path)
    source = tmp_path / "files" / "old"
    source.write_bytes(b"truncated or changed")
    target = Store(tmp_path)
    with pytest.raises(ValueError, match="size"):
        target.migrate_sqlite()
    with pytest.raises(LookupError):
        target.visible("library", "legacy")
    source.write_bytes(b"old")
    target.migrate_sqlite()
    assert source.read_bytes() == b"old"
    with closing(sqlite3.connect(tmp_path / "catalog.sqlite3")) as db:
        table = db.execute("SELECT name FROM sqlite_master WHERE name='media_objects'")
        assert table.fetchone() is None
    client = create_app(tmp_path).test_client()
    url = "/v1/containers/library/resources/old"
    assert client.get(url, headers=_bearer("legacy")).data == b"old"
