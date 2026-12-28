"""Exercise MediaMan administration and HTTP access using temporary storage."""

import csv
import hashlib
import http.client
from io import BytesIO, StringIO
import json
import os
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from email.message import Message
from pathlib import Path
from uuid import uuid4

import click
import psycopg2
import pytest
from click.testing import CliRunner

from mediaman import audit, credentials
from mediaman.api import create_app
from mediaman.cli import _commands
from mediaman.client import delete_resource, download_resource, read_catalog
from mediaman.store import Store

_TEST_URL = os.getenv("MEDIAMAN_TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def sqlite_backend(monkeypatch):
    """Keep tests independent of the operator's database configuration."""
    monkeypatch.setenv("MEDIAMAN_BACKEND", "sqlite")
    monkeypatch.delenv("MEDIAMAN_DATABASE_URL", raising=False)
    monkeypatch.delenv("MEDIAMAN_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("MEDIAMAN_TOKEN", raising=False)
    monkeypatch.delenv("MEDIAMAN_URL", raising=False)
    monkeypatch.delenv("MEDIAMAN_CA_FILE", raising=False)
    monkeypatch.delenv("MEDIAMAN_MQTT_HOST", raising=False)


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


def _login_csrf(client):
    """Read the form token for a new login attempt."""
    client.get("/login")
    with client.session_transaction() as session:
        return session["csrf"]


def _web_login(client, token):
    response = client.post("/login", data={"csrf": _login_csrf(client), "token": token})
    assert response.status_code == 303
    with client.session_transaction() as session:
        return session["csrf"]


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg")
def test_media_properties(tmp_path, backend):
    """Preserve separate track lengths and tags, including across copies and renames."""
    source = tmp_path / "clip.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=128x72:r=24:d=2",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=1",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.5",
        "-map", "0", "-map", "1", "-map", "2", "-c:v", "mpeg4", "-c:a", "pcm_s16le",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=spa",
        "-metadata", "title=Test <script>", str(source),
    ], check=True)
    store = Store(tmp_path)
    store.create("library")
    store.create("archive", public=True)
    store.create_user("alice")
    store.create_profile("editors")
    store.assign("alice", "editors")
    store.allow("library", "editors", upload=True)
    token = store.issue_token("alice")
    client = create_app(store).test_client()
    with source.open("rb") as stream:
        response = client.post("/v1/containers/library/resources", headers=_bearer(token),
                               data={"file": (stream, "clip.mkv")})
    assert response.status_code == 201
    resource = response.json["id"]
    path = f"/v1/resources/{resource}/metadata"
    assert client.get(path).status_code == 401
    report = client.get(path, headers=_bearer(token)).json["ffprobe"]
    assert "filename" not in report["format"]
    assert report["streams"][1]["tags"]["ENCODER"].endswith("pcm_s16le")
    assert report["streams"][2]["sample_rate"] == "48000"
    assert report["streams"][0]["disposition"]["attached_pic"] == 0
    item = client.get("/v1/catalog", headers=_bearer(token)).json["containers"]["library"]["resources"][0]
    assert item["properties"]["Tracks"] == 3
    assert item["properties"]["Duration"] == "0:00:02.000"
    assert "ffprobe" not in item
    _web_login(client, token)
    detail = client.get(f"/resources/{resource}").data
    for value in ("128 × 72", "24 fps", "Audio #1", "Audio #2", "0:00:01.000", "0:00:01.500",
                  "44100 Hz", "48000 Hz", "eng", "spa", "Full FFprobe report", "Test &lt;script&gt;"):
        assert value.encode() in detail
    assert b"Test <script>" not in detail
    store.deny("library", "editors")
    assert client.get(path, headers=_bearer(token)).status_code == 404
    copied = store.transfer_resource(resource, "archive", copy=True)
    store.rename_resource(copied, "clip.bin")
    store.delete_resource(resource)
    assert client.get(f"/v1/resources/{copied}/metadata").json["ffprobe"] == report
    store.delete_resource(copied)
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM media_metadata").fetchone()[0] == 0


def test_index_metadata(tmp_path, backend, monkeypatch):
    """Missing FFprobe never blocks imports, and indexing visits a shared object once."""
    store = Store(tmp_path)
    store.create("library", public=True)
    store.create_user("alice")
    image = Path(__file__).parents[1] / "mediaman/static/cover.webp"

    def missing_ffprobe(*args, **kwargs):
        raise FileNotFoundError("ffprobe")

    with monkeypatch.context() as missing:
        missing.setattr("mediaman.probe.subprocess.run", missing_ffprobe)
        original = store.add("library", image, "alice")
    copy = store.transfer_resource(original, "library", copy=True, folder="copies")
    client = create_app(store).test_client()
    path = f"/v1/resources/{copy}/metadata"
    assert client.get(path).json["ffprobe"] is None
    assert client.get(f"/v1/resources/{original}").data == image.read_bytes()
    if shutil.which("ffprobe"):
        assert _run(tmp_path, "index-metadata") == "Indexed 1 media objects."
        assert client.get(path).json["ffprobe"]["streams"][0]["codec_name"] == "webp"
        assert store.visible("library", "", copy)[0]["properties"]["Image"].startswith("webp · ")
        assert store.index_metadata() == 0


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
    token = store.issue_token("bob")
    _web_login(reader, token)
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
        assert reader.get(f"/v1/resources/{resource_id}/thumbnail",
                              headers=_bearer(token)).data == response.data
    store.deny("library", "reviewers")
    assert reader.get(poster).status_code == 404
    store.delete_resource(resource_id)
    assert store.video_poster(resource_id) is None

    store.allow("library", "reviewers")
    invalid = store.import_media("library", "broken.mp4", BytesIO(b"invalid"), "bob")
    assert reader.get(f"/media/{invalid}/poster").status_code == 404
    assert reader.get(f"/media/{invalid}").data == b"invalid"


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="Requires FFmpeg")
def test_image_thumbnail(tmp_path, backend, monkeypatch):
    """Check that the API scales, caches and reauthorizes image previews."""
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    store.create_profile("reviewers")
    store.assign("alice", "reviewers")
    token = store.issue_token("alice")
    image = subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=960x480",
        "-frames:v", "1", "-threads", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1",
    ])
    resource = store.import_media("library", "scene.png", BytesIO(image), "alice")
    path = f"/v1/resources/{resource}/thumbnail"
    client = create_app(store).test_client()
    assert client.get(path).status_code == 401
    assert client.get(path, headers=_bearer(token)).status_code == 404
    store.allow("library", "reviewers")
    preview = client.get(path, headers=_bearer(token))
    assert preview.mimetype == "image/jpeg"
    assert preview.cache_control.no_store
    assert subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", "pipe:0",
    ], input=preview.data).strip() == b"480,240"
    monkeypatch.setattr(store, "stream", pytest.fail)
    assert client.get(path, headers=_bearer(token)).data == preview.data
    store.deny("library", "reviewers")
    assert client.get(path, headers=_bearer(token)).status_code == 404


def test_preview_after_rename(tmp_path, backend, monkeypatch):
    """A corrected extension must replace a cached failure and reject a late stale result."""
    store = Store(tmp_path)
    store.create("library", public=True)
    store.create_user("alice")
    resource = store.import_media("library", "scene.mp4", BytesIO(b"image"), "alice")
    path = f"/v1/resources/{resource}/thumbnail"
    client = create_app(store).test_client()
    monkeypatch.setattr("mediaman.poster.midpoint_jpeg", lambda chunks: b"")
    monkeypatch.setattr("mediaman.poster.image_jpeg", lambda chunks: b"jpeg")
    assert client.get(path).status_code == 404
    assert store.video_poster(resource) == b""
    store.rename_resource(resource, "scene.png")
    assert store.video_poster(resource) is None
    store.cache_video_poster(resource, b"", media_type="video/mp4")
    assert client.get(path).data == b"jpeg"
    store.rename_resource(resource, "renamed.png")
    assert store.video_poster(resource) == b"jpeg"
    store.rename_resource(resource, "renamed.mp4")
    assert store.video_poster(resource) is None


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


def test_user_access(tmp_path, backend):
    """Only the administrator can suspend and restore a reader's existing access."""
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    store.create_user("bob")
    store.create_profile("editors")
    store.assign("alice", "editors")
    store.allow("library", "editors", upload=True, manage=True)
    token = store.issue_token("alice")
    digest = hashlib.sha256(token.encode()).digest()
    resource_id = store.import_media("library", "draft.txt", BytesIO(b"private"), "alice")
    app = create_app(store, admin_key="test-admin")
    admin, reader, other = app.test_client(), app.test_client(), app.test_client()
    admin_csrf = _web_login(admin, "test-admin")
    _web_login(reader, token)
    other_csrf = _web_login(other, store.issue_token("bob"))
    access = "/users/alice/access"
    media = f"/media/{resource_id}"
    api = "/v1/containers/library/resources"
    headers = _bearer(token)
    assert reader.get(media).data == b"private"
    assert b"Disable access" in admin.get("/users").data
    assert admin.post(access, data={"action": "disable"}).status_code == 403
    assert admin.post(access, data={"csrf": admin_csrf, "action": "disable"}).status_code == 303
    assert other.post(access, data={"csrf": other_csrf, "action": "enable"}).status_code == 403
    page = admin.get("/users").data
    assert b"Disabled" in page and b"Enable access" in page
    assert reader.get(media).status_code == 401
    login = reader.post("/login", data={"csrf": _login_csrf(reader), "token": token})
    assert login.status_code == 200
    assert reader.get("/").status_code == 302
    assert reader.get("/v1/catalog", headers=headers).status_code == 401
    assert reader.get(f"{api}/{resource_id}", headers=headers).status_code == 401
    assert reader.post(api, headers=headers).status_code == 401
    assert store.container_access(digest) == {}
    with pytest.raises(PermissionError):
        store.user_upload("library", "new.txt", BytesIO(b"new"), digest)
    with pytest.raises(PermissionError):
        store.delete_resource(resource_id, digest=digest)
    assert json.loads(_run(tmp_path, "list-users", "--json"))["alice"] == {
        "active": True, "disabled": True, "creator": True, "profiles": ["editors"],
    }
    assert admin.post(access, data={"csrf": admin_csrf, "action": "enable"}).status_code == 303
    _web_login(reader, token)
    assert reader.get(media).data == b"private"
    assert reader.get(api, headers=headers).json["resources"][0]["creator"] == "alice"
    assert store.container_access(digest)["library"]["can_manage"]
    changes = [
        entry for entry in store.transactions() if entry["action"] in ("disable_user", "enable_user")
    ]
    assert [entry["action"] for entry in changes] == ["enable_user", "disable_user"]
    for entry in changes:
        assert entry["actor_kind"] == "admin"
        assert entry["details"] == {"username": "alice"}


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


def test_concurrent_upload_names(tmp_path, backend):
    """Allocate names across users and preserve independent folder namespaces."""
    store = Store(tmp_path)
    store.create("library")
    store.create_profile("writers")
    store.allow("library", "writers", upload=True)
    for user in ("alice", "bob"):
        store.create_user(user)
        store.assign(user, "writers")
    tokens = [store.issue_token(user) for user in ("alice", "bob")]
    app = create_app(store, admin_key="test-admin")

    def upload(token, folder="scenes"):
        """Send a file using an independent request and database connection."""
        response = app.test_client().post(
            "/v1/containers/library/resources", headers=_bearer(token),
            data={"folder": folder, "file": (BytesIO(b"clip"), "scene.mp4")},
        )
        assert response.status_code == 201
        return response.json

    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(upload, tokens * 2))
    assert {item["filename"] for item in receipts} == {
        "scene.mp4", "scene (2).mp4", "scene (3).mp4", "scene (4).mp4",
    }
    assert len({item["id"] for item in receipts}) == 4
    assert upload(tokens[0], "other")["filename"] == "scene.mp4"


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


def test_transaction_history(tmp_path, backend):
    """Preserve the actual actor, previous values and copy lineage after deletion."""
    store = Store(tmp_path)
    store.create("library")
    store.create("archive")
    store.create_user("alice")
    store.create_user("editor")
    store.create_profile("staff")
    store.assign("editor", "staff")
    store.allow("library", "staff", manage=True)
    store.allow("archive", "staff", upload=True)
    token = store.issue_token("editor")
    app = create_app(store, admin_key="test-admin")
    admin = app.test_client()
    csrf = _web_login(admin, "test-admin")
    response = admin.post("/resources", data={
        "csrf": csrf, "creator": "alice", "container": "library",
        "description": "Draft", "file": (BytesIO(b"notes"), "draft.txt"),
    })
    resource_id = response.location.rsplit("/", 1)[-1]
    editor = app.test_client()
    csrf = _web_login(editor, token)
    assert editor.get("/transactions").status_code == 403
    assert b"Transactions" not in editor.get("/").data
    assert editor.post(response.location + "/rename", data={
        "csrf": csrf, "filename": "../invalid.txt",
    }).status_code == 400
    assert editor.post(response.location + "/rename", data={
        "csrf": csrf, "filename": "final.txt",
    }).status_code == 303
    assert editor.post(response.location + "/description", data={
        "csrf": csrf, "description": "Final <script>",
    }).status_code == 303
    assert editor.get(f"/media/{resource_id}?download=1").data == b"notes"
    copy = editor.post(response.location + "/transfer", data={
        "csrf": csrf, "action": "copy", "container": "archive",
    })
    copy_id = copy.location.rsplit("/", 1)[-1]
    _run(tmp_path, "rename", copy_id, "backup.txt")
    _run(tmp_path, "move", copy_id, "library")
    assert editor.post(response.location + "/delete", data={"csrf": csrf}).status_code == 303
    store.delete_resource(copy_id)
    store.delete_user("alice")
    store.delete_user("editor")

    entries = Store(tmp_path).transactions(resource_id=resource_id)
    assert [entry["action"] for entry in entries] == [
        "delete", "copy", "download", "edit_description", "rename", "rename", "upload",
    ]
    deleted, copied, download, changed, renamed, rejected, uploaded = entries
    assert rejected["details"]["status"] == 400 and rejected["filename"] is None
    assert deleted["actor"] == "editor" and deleted["filename"] == "final.txt"
    assert copied["copy_id"] == copy_id and copied["details"]["destination"] == "archive"
    assert download["details"]["status"] == 200
    assert changed["details"] == {"before": "Draft", "after": "Final <script>"}
    assert renamed["filename"] == "draft.txt" and renamed["details"]["new_filename"] == "final.txt"
    assert uploaded["actor_kind"] == "admin" and uploaded["details"]["creator"] == "alice"
    assert all(event["occurred_at"].endswith("+00:00") for event in entries)
    history = admin.get(f"/v1/transactions?resource_id={copy_id}", headers=_bearer("test-admin")).json
    assert [event["action"] for event in history] == ["delete", "move", "rename", "copy"]
    assert history[-1] == copied
    page = admin.get(f"/transactions?resource_id={resource_id}")
    assert page.status_code == 200 and b"Final &lt;script&gt;" in page.data
    assert b"backup.txt" not in page.data
    assert token not in json.dumps(store.transactions(limit=100))
    assert b"test-admin" not in admin.get("/transactions").data
    assert admin.get("/transactions?actor=editor").status_code == 200


def test_transaction_admin_access(tmp_path, backend, monkeypatch):
    """Require the configured administrator key even for managers and public catalogs."""
    store = Store(tmp_path)
    store.create("public", public=True)
    store.create_user("manager")
    store.create_profile("staff")
    store.assign("manager", "staff")
    store.allow("public", "staff", manage=True)
    token = store.issue_token("manager")
    url = "/v1/transactions"
    assert create_app(store).test_client().get(url, headers=_bearer("key")).status_code == 401
    monkeypatch.setenv("MEDIAMAN_ADMIN_TOKEN", "key")
    client = create_app(store).test_client()
    _web_login(client, token)
    assert client.get("/transactions").status_code == 403
    assert client.get("/transactions?format=csv").status_code == 403
    for headers in ({}, _bearer(token), _bearer("wrong-key"), {"Authorization": "Basic key"}):
        response = client.get(url, headers=headers)
        assert response.status_code == 401
        assert response.json == {"error": "Unauthorized"}
        assert client.get(url + "?format=csv", headers=headers).status_code == 401
    for limit in ("0", "-1", "1001", "bad"):
        assert client.get(f"{url}?limit={limit}", headers=_bearer("key")).status_code == 400
    response = client.get(url, headers=_bearer("key"))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "wrong-key" not in response.text and token not in response.text
    event = store.transactions(limit=1)[0]
    assert (event["action"], event["actor_kind"], event["channel"]) == ("transactions", "admin", "api")


def test_transaction_csv(tmp_path, backend):
    """Export all matching rows in order, including copy history and quoted UTF-8 text."""
    store = Store(tmp_path)
    store.create("library")
    store.create("archive")
    store.create_user("alice")
    name = 'Résumé, "draft".txt'
    description = 'First line\nSecond line, "quoted"'
    resource = store.import_media("library", name, BytesIO(b"notes"), "alice", description=description)
    copy_id = store.transfer_resource(resource, "archive", copy=True)
    for revision in range(51):
        store.edit_description(resource, f"Revision {revision}")
    store.rename_resource(resource, "=formula.txt")
    store.delete_resource(resource)
    app = create_app(store, admin_key="key")
    client = app.test_client()
    assert client.get("/transactions?format=csv").status_code == 302
    _web_login(client, "key")
    page = client.get(f"/transactions?resource_id={resource}")
    assert b"Export CSV" in page.data and b"format=csv" in page.data
    url = f"/transactions?format=csv&resource_id={resource}"
    response = client.get(url + "&before=ignored")
    assert response.status_code == 200 and response.mimetype == "text/csv"
    assert response.headers["Content-Disposition"] == "attachment; filename=transactions.csv"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.content_length == len(response.data)
    rows = list(csv.DictReader(StringIO(response.text, newline="")))
    assert len(rows) == 55
    assert [row["id"] for row in rows] == [
        entry["id"] for entry in store.transactions(resource_id=resource, limit=100)
    ]
    assert rows[0]["filename"] == "'=formula.txt"
    assert rows[-2]["copy_id"] == copy_id
    assert rows[-1]["filename"] == name
    assert json.loads(rows[-1]["details"])["description"] == description
    assert store.transactions(limit=1)[0]["details"]["count"] == 55
    api = client.get("/v1" + url, headers=_bearer("key"))
    assert api.data == response.data
    empty = client.get("/transactions?format=csv&actor=missing")
    assert empty.text == response.text.splitlines()[0] + "\r\n"


def test_desktop_client(tmp_path, monkeypatch):
    """Keep remote tokens on HTTPS and publish a download only after it completes."""
    url = "https://media.example"
    token = "reader-token"
    output = tmp_path / "notes.txt"
    output.write_bytes(b"previous")
    with pytest.raises(click.BadParameter, match="HTTPS"):
        read_catalog("http://media.example", token, require_tls=True)

    class Connection:
        """Return a catalog followed by an interrupted file transfer."""

        def __init__(self, host, port, timeout):
            assert host == "media.example"

        def request(self, method, path, headers):
            """Check that both requests use the same bearer token."""
            assert method == "GET" and headers["Authorization"] == "Bearer " + token
            self.path = path

        def getresponse(self):
            """Return a catalog or a partial download with missing bytes."""
            if self.path == "/v1/catalog":
                response = BytesIO(b'{"username":"alice","containers":{}}')
                response.length = 0
            else:
                assert self.path == "/v1/resources/abc"
                response = BytesIO(b"partial")
                response.length = 8
            response.status = 200
            return response

        def close(self):
            """Release the mock connection."""

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    assert read_catalog(url, token, require_tls=True)["username"] == "alice"
    with pytest.raises(click.ClickException, match="Incomplete"):
        download_resource(url, token, "abc", output)
    assert output.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [output]


def test_client_config(tmp_path, monkeypatch):
    """Resolve connection settings per invocation with Click's normal option precedence."""
    monkeypatch.chdir(tmp_path)
    config = Path(".mediaman.conf")
    ca = Path("local root.crt")
    ca.touch()
    calls = []

    def catalog(url, token, *, ca_file, require_tls):
        """Capture the effective settings without connecting to a server."""
        calls.append((url, ca_file))
        return {"containers": {}}

    monkeypatch.setattr("mediaman.cli.read_catalog", catalog)
    monkeypatch.setattr(credentials, "read_token", lambda url: "saved-token")
    _run(tmp_path, "catalog")
    assert calls[-1] == ("http://127.0.0.1:8000", None)
    config.write_text("url = https://pi.example\nca_file = local root.crt\n")
    _run(tmp_path, "catalog")
    _run(tmp_path, "list-containers", "--keyring")
    assert calls[-2:] == [("https://pi.example", ca)] * 2

    config.write_text('MEDIAMAN_URL=https://other.example\nMEDIAMAN_CA_FILE="~/root.crt"\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    Path("root.crt").touch()
    _run(tmp_path, "catalog")
    assert calls[-1] == ("https://other.example", tmp_path / "root.crt")
    monkeypatch.setenv("MEDIAMAN_URL", "https://env.example")
    monkeypatch.setenv("MEDIAMAN_CA_FILE", str(ca))
    _run(tmp_path, "catalog")
    assert calls[-1] == ("https://env.example", ca)
    _run(tmp_path, "catalog", "--url", "https://flag.example", "--ca-file", "root.crt")
    assert calls[-1] == ("https://flag.example", Path("root.crt"))

    config.write_text("invalid setting\n")
    result = CliRunner().invoke(_commands, ["catalog"])
    assert result.exit_code != 0 and ".mediaman.conf" in result.output
    assert "User" in _run(tmp_path, "list-users")


def test_listing_properties(tmp_path, monkeypatch):
    """Show the same compact properties for local and keyring listings, including mixed catalogs."""
    monkeypatch.chdir(tmp_path)
    resource = {
        "path": "library/clip.mkv", "size": 100, "creator": "alice", "last_modified": "2026-01-01T00:00:00Z",
        "media_type": "video/x-matroska", "id": "clip", "description": "",
        "properties": {"Duration": "0:00:02.000", "Tracks": 3},
    }
    files = [resource, dict(resource, path="library/other.mkv", id="other")]
    del files[1]["properties"]
    monkeypatch.setattr(Store, "list_files", lambda store, container: files)
    monkeypatch.setattr(credentials, "read_token", lambda url: "saved-token")
    monkeypatch.setattr("mediaman.cli.read_catalog", lambda *args, **kwargs: {
        "containers": {"library": {"resources": files}},
    })
    for options in ([], ["--keyring"]):
        header, _, clip, other = _run(tmp_path, "list-files", *options).splitlines()
        assert header.endswith("Properties")
        assert clip.endswith("Duration 0:00:02.000 · Tracks 3")
        assert other.endswith("-")
        entries = json.loads(_run(tmp_path, "list-files", *options, "--json"))
        assert entries[0]["properties"] == resource["properties"]
        assert "properties" not in entries[1]


def test_credential_destinations(tmp_path, monkeypatch):
    """Reject untrusted destinations before opening a connection or prompting for a key."""
    monkeypatch.chdir(tmp_path)
    config = Path(".mediaman.conf")
    config.write_text("url = http://media.example\n")
    runner = CliRunner()
    monkeypatch.setenv("MEDIAMAN_TOKEN", "reader-token")
    monkeypatch.setenv("MEDIAMAN_ADMIN_TOKEN", "admin-token")
    monkeypatch.setattr(http.client, "HTTPConnection", pytest.fail)
    monkeypatch.setattr(http.client, "HTTPSConnection", pytest.fail)
    result = runner.invoke(_commands, ["catalog"])
    assert result.exit_code != 0 and "HTTPS" in result.output
    with pytest.raises(click.BadParameter, match="HTTPS"):
        read_catalog("http://media.example", "reader-token")

    config.write_text("url = https://media.example\n")
    for command in ("catalog", "transactions", "browser"):
        result = runner.invoke(_commands, [command])
        assert result.exit_code != 0 and "--url" in result.output
        assert "reader-token" not in result.output and "admin-token" not in result.output
    monkeypatch.delenv("MEDIAMAN_ADMIN_TOKEN")
    result = runner.invoke(_commands, ["transactions"], input="admin-token\n")
    assert result.exit_code != 0 and "--url" in result.output and "Administrator key" not in result.output

    Path("root.crt").touch()
    config.write_text("ca_file = root.crt\n")
    result = runner.invoke(_commands, ["catalog", "--url", "https://media.example"])
    assert result.exit_code != 0 and "--ca-file" in result.output

    def catalog(url, token, *, ca_file, require_tls):
        """Capture the authorized request after explicit settings override the directory."""
        assert (url, token, ca_file) == ("https://trusted.example", "reader-token", Path("root.crt"))
        return {"containers": {}}

    monkeypatch.setattr("mediaman.cli.read_catalog", catalog)
    config.write_text("url = https://media.example\nca_file = root.crt\n")
    monkeypatch.setenv("MEDIAMAN_URL", "https://trusted.example")
    monkeypatch.setenv("MEDIAMAN_CA_FILE", "root.crt")
    assert runner.invoke(_commands, ["catalog"]).exit_code == 0


def test_keyring_transfers(tmp_path, monkeypatch):
    """Exercise the CLI, streamed multipart request and download against the Flask API."""
    monkeypatch.chdir(tmp_path)
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    store.create_user("bob")
    store.create_profile("writers")
    store.assign("alice", "writers")
    store.assign("bob", "writers")
    store.create("private")
    store.allow("library", "writers", upload=True)
    token = store.issue_token("alice")
    client = create_app(store, admin_key="test-admin").test_client()
    monkeypatch.setattr(credentials, "read_token", lambda url: token)
    monkeypatch.setenv("MEDIAMAN_TOKEN", "ignored")

    class Connection:
        """Send the client's request through Flask without opening a socket."""

        def __init__(self, host, port, timeout):
            self.response = None

        def request(self, method, path, body=None, headers=None):
            """Verify streaming and content length before handing the body to Flask."""
            data = b"".join(body) if body else b""
            if body:
                assert len(data) == int(headers["Content-Length"])
            self.response = client.open(path, method=method, headers=headers, data=data or None)

        def getresponse(self):
            """Expose the HTTP response body and its length."""
            stream = BytesIO(self.response.data)
            stream.status = self.response.status_code
            stream.reason = self.response.status
            stream.length = self.response.content_length
            return stream

        def close(self):
            """Release the in-memory response."""
            self.response.close()

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    source = tmp_path / "scene.mp4"
    source.write_bytes(b"video" * 100000)
    runner = CliRunner()
    catalog = runner.invoke(_commands, ["catalog", "--keyring"])
    assert catalog.exit_code == 0, catalog.exception
    assert json.loads(catalog.stdout)["username"] == "alice"
    assert token not in catalog.output
    upload = runner.invoke(_commands, ["upload", "--progress", "--folder", "new/scenes",
                                       "--filename", "Scène.mp4", "library", str(source)])
    assert upload.exit_code == 0, upload.exception
    receipt = json.loads(upload.stdout)
    assert receipt["filename"] == "Scène.mp4"
    target = tmp_path / "copy.mp4"
    download = runner.invoke(_commands, ["download", "--progress", receipt["id"], str(target)])
    assert download.exit_code == 0, download.output
    assert target.read_bytes() == source.read_bytes()
    for result in (upload, download):
        assert "progress 262144 500000" in result.stderr
        assert "progress 500000 500000" in result.stderr
        assert token not in result.output

    local = tmp_path / "unused"
    options = ["--keyring", "--url", "http://127.0.0.1:8000"]
    assert _run(local, "list-containers", *options).splitlines()[-1].split() == [
        "library", "no", "yes", "no",
    ]
    assert "library/new/scenes/Scène.mp4" in _run(local, "list-files", *options)
    assert "alice" in _run(local, "list-users", *options)
    assert "writers" in _run(local, "list-profiles", *options)
    options.append("--json")
    assert json.loads(_run(local, "list-containers", *options)) == {
        "library": {"public": False, "upload": True, "manage": False},
    }
    files = json.loads(_run(local, "list-files", *options))
    assert files == json.loads(_run(local, "list-files", "library", *options))
    assert files[0]["container"] == "library" and files[0]["id"] == receipt["id"]
    assert json.loads(_run(local, "list-users", *options)) == {
        "alice": {"active": True, "disabled": False, "creator": True, "profiles": ["writers"]},
    }
    assert json.loads(_run(local, "list-profiles", *options)) == {"writers": ["alice"]}
    denied = runner.invoke(_commands, ["--data-dir", str(local), "list-files", "private", *options])
    assert denied.exit_code != 0 and "inaccessible" in denied.output
    assert not local.exists()
    with pytest.raises(click.ClickException, match="403"):
        delete_resource("http://127.0.0.1:8000", token, receipt["id"])
    store.allow("library", "writers", manage=True)
    delete_resource("http://127.0.0.1:8000", token, receipt["id"])
    assert store.visible("library", token) == []


def test_api_delete(tmp_path, backend):
    """Require current management rights and record exactly one successful API deletion."""
    store = Store(tmp_path)
    store.create("library", public=True)
    store.create_user("editor")
    store.create_profile("staff")
    store.assign("editor", "staff")
    store.allow("library", "staff", manage=True)
    token = store.issue_token("editor")
    resource = store.import_media("library", "notes.txt", BytesIO(b"notes"), "editor")
    client = create_app(store, admin_key="admin-key").test_client()
    path = f"/v1/resources/{resource}"
    for headers in ({}, _bearer("admin-key"), _bearer("invalid")):
        assert client.delete(path, headers=headers).status_code == 401
    headers = _bearer(token)
    assert client.get("/v1/catalog", headers=headers).json["containers"]["library"]["manage"]
    store.allow("library", "staff", upload=True)
    assert client.delete(path, headers=headers).status_code == 403
    assert client.get(path, headers=headers).data == b"notes"
    store.allow("library", "staff", manage=True)
    result = client.delete(path, headers=headers)
    assert result.status_code == 204 and not result.data
    assert client.delete(path, headers=headers).status_code == 404
    assert client.get(path, headers=headers).status_code == 404
    history = store.transactions(resource_id=resource)
    deleted = [event for event in history if event["action"] == "delete" and "status" not in event["details"]]
    assert len(deleted) == 1
    assert (deleted[0]["actor"], deleted[0]["channel"]) == ("editor", "api")


def test_directory_access(tmp_path, backend):
    """Restrict account and membership details to enabled users and administrators."""
    store = Store(tmp_path)
    store.create_user("reader")
    store.create_user("other")
    store.create_profile("staff")
    store.assign("other", "staff")
    token = store.issue_token("reader")
    client = create_app(store, admin_key="admin-key").test_client()
    url = "/v1/directory"
    response = client.get(url, headers=_bearer(token))
    assert response.json["profiles"] == {}
    assert set(response.json["users"]) == {"reader"}
    response = client.get(url, headers=_bearer("admin-key"))
    assert response.json["profiles"] == {"staff": ["other"]}
    assert set(response.json["users"]) == {"reader", "other"}
    assert token not in response.text
    store.set_user_disabled("reader", True)
    for headers in ({}, _bearer(token), _bearer("wrong-key")):
        assert client.get(url, headers=headers).status_code == 401
    store.set_user_disabled("reader", False)
    store.revoke_token("reader")
    assert client.get(url, headers=_bearer(token)).status_code == 401


def test_transaction_cli(tmp_path, monkeypatch):
    """Send CLI history requests to the server without opening a local database."""
    monkeypatch.chdir(tmp_path)
    store = Store(tmp_path)
    store.create_user("reader")
    token = store.issue_token("reader")
    client = create_app(store, admin_key="server-key").test_client()

    class Connection:
        """Adapt the Flask test client to the CLI HTTP transport."""

        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8000)

        def request(self, method, path, headers):
            """Route the request through the real server authorization checks."""
            response = client.open(path, method=method, headers=headers)
            self.response = BytesIO(response.data)
            self.response.status = response.status_code
            self.response.reason = response.status.split(" ", 1)[1]
            self.response.length = response.content_length
            self.response.headers = Message()
            self.response.headers["Content-Type"] = response.content_type

        def getresponse(self):
            """Return the response body and HTTP status."""
            return self.response

        def close(self):
            """Close the in-memory response."""
            self.response.close()

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    monkeypatch.setenv("MEDIAMAN_TOKEN", token)
    args = ["--data-dir", str(tmp_path / "unused"), "transactions"]
    runner = CliRunner()
    assert runner.invoke(_commands, args).exit_code != 0
    denied = runner.invoke(_commands, args, env={"MEDIAMAN_ADMIN_TOKEN": token})
    assert denied.exit_code != 0 and "401" in denied.output and token not in denied.output
    result = runner.invoke(_commands, args + ["--actor", audit.LOCAL.name, "--limit", "1"],
                           env={"MEDIAMAN_ADMIN_TOKEN": "server-key"})
    assert result.exit_code == 0
    entries = json.loads(result.output)
    assert len(entries) == 1 and entries[0]["action"] == "issue_token"
    prompted = runner.invoke(_commands, args + ["--before", entries[0]["id"]], input="server-key\n")
    assert prompted.exit_code == 0 and "server-key" not in prompted.output
    assert "create_user" in prompted.output
    assert not (tmp_path / "unused").exists()
    output = tmp_path / "history.csv"
    output.write_text("previous")
    export = args + ["--csv", "--output", str(output), "--actor", audit.LOCAL.name]
    denied = runner.invoke(_commands, export, env={"MEDIAMAN_ADMIN_TOKEN": token})
    assert denied.exit_code != 0 and output.read_text() == "previous"
    env = {"MEDIAMAN_ADMIN_TOKEN": "server-key"}
    result = runner.invoke(_commands, export, env=env)
    assert result.exit_code == 0
    with output.open(newline="", encoding="utf-8") as file:
        assert [row["action"] for row in csv.DictReader(file)] == ["issue_token", "create_user"]
    stdout = runner.invoke(_commands, args + ["--csv", "--limit", "1"], env=env)
    assert stdout.exit_code == 0
    assert [row["action"] for row in csv.DictReader(StringIO(stdout.output))] == ["export_transactions"]

    def interrupted(self):
        self.response.length = 100
        return self.response

    monkeypatch.setattr(Connection, "getresponse", interrupted)
    previous = output.read_bytes()
    assert runner.invoke(_commands, export, env=env).exit_code != 0
    assert output.read_bytes() == previous


def test_transaction_access(tmp_path, backend):
    """Distinguish API uploads, metadata, partial reads, anonymous access and failures."""
    store = Store(tmp_path)
    store.create("library", public=True)
    store.create_user("alice")
    store.create_profile("writers")
    store.assign("alice", "writers")
    store.allow("library", "writers", upload=True)
    token = store.issue_token("alice")
    client = create_app(store).test_client()
    base = "/v1/containers/library/resources"
    headers = _bearer(token)
    result = client.post(base, headers=headers, data={"file": (BytesIO(b"sample"), "file.txt")})
    url = result.location
    assert client.get(base, headers=headers).status_code == 200
    assert client.head(url).status_code == 200
    assert client.get(url, headers={**headers, "Range": "bytes=1-2"}).data == b"am"
    assert client.get(url, headers={"Range": "bytes=99-"}).status_code == 416
    assert client.get("/v1/catalog", headers=headers).status_code == 200
    assert client.get("/health").status_code == 200
    events = store.transactions(resource_id=result.json["id"])
    assert [entry["actor"] for entry in events] == ["Anonymous", "alice", "Anonymous", "alice"]
    assert events[0]["details"]["status"] == 416
    assert events[1]["details"] == {"method": "GET", "status": 206, "range": "bytes 1-2/6"}
    assert events[2]["details"]["method"] == "HEAD"
    assert events[3]["action"] == "upload" and events[3]["channel"] == "api"
    assert [event["action"] for event in store.transactions(actor="alice")] == [
        "list_catalog", "read_media", "list_resources", "upload",
    ]
    assert token not in json.dumps(store.transactions())
    headers = {"Authorization": "Bearer invalid-token"}
    assert client.get("/v1/catalog", headers=headers).status_code == 401
    assert "invalid-token" not in json.dumps(store.transactions())


def test_sqlite_access_during_write(tmp_path):
    """Keep reads and history available while another connection holds the writer lock."""
    store = Store(tmp_path, "sqlite")
    store.create("library", public=True)
    store.create_user("alice")
    resource = store.import_media("library", "note.txt", BytesIO(b"sample"), "alice")
    client = create_app(store).test_client()
    url = f"/v1/resources/{resource}"
    with store._connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE resources SET size = 0 WHERE id = ?", (resource,))
        assert client.get(url).data == b"sample"
        part = client.get(url, headers={"Range": "bytes=1-2"})
        assert part.status_code == 206 and part.data == b"am"
        events = store.transactions(resource_id=resource)
        assert [event["action"] for event in events] == ["read_media", "read_media", "import"]
        assert events[0]["details"]["range"] == "bytes 1-2/6"
        output = BytesIO()
        assert store.export_transactions(output, resource_id=resource) == 3
        assert [row["id"] for row in csv.DictReader(StringIO(output.getvalue().decode()))] == [
            event["id"] for event in events
        ]
        writer.rollback()

    # A restart recovers the records even if there was no later HTTP request.
    reopened = Store(tmp_path, "sqlite")
    assert reopened.transactions(resource_id=resource) == events
    with reopened._connect() as db:
        assert audit.read(db, resource_id=resource) == events
    assert Store(tmp_path, "sqlite").transactions(resource_id=resource) == events


def test_transaction_pagination_and_rollback(tmp_path, backend, monkeypatch):
    """Keep pages stable during new activity and roll back changes if logging fails."""
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    resource_id = store.import_media("library", "note.txt", BytesIO(b"text"), "alice")
    first = store.transactions(limit=1)
    assert first[0]["action"] == "import"
    store.rename_resource(resource_id, "new.txt")
    older = store.transactions(before=first[0]["id"])
    assert [entry["action"] for entry in older] == ["create_user", "create_container"]

    original = audit.record
    pending = [dict(row) for row in store.pending_changes()]

    def fail_after_insert(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("Failed to commit log")

    monkeypatch.setattr(audit, "record", fail_after_insert)
    with pytest.raises(RuntimeError):
        store.delete_resource(resource_id)
    assert store.browse(b"", admin=True)[0]["filename"] == "new.txt"
    assert store.transactions(resource_id=resource_id)[0]["action"] == "rename"
    assert [dict(row) for row in store.pending_changes()] == pending


def test_container_changes(tmp_path, backend):
    """Filter changes by current access and preserve updates racing a broker acknowledgment."""
    store = Store(tmp_path)
    store.create("private")
    store.create("public", public=True)
    store.create_user("alice")
    store.create_profile("readers")
    store.assign("alice", "readers")
    store.allow("private", "readers")
    headers = _bearer(store.issue_token("alice"))
    client = create_app(store).test_client()
    url = "/v1/changes"
    anonymous = client.get(url).json
    assert set(anonymous["containers"]) == {"public"}
    initial = client.get(url, headers=headers).json
    assert set(initial["containers"]) == {"private", "public"}
    assert client.get("/v1/catalog", headers=headers).headers["X-MediaMan-Revision"] == initial["revision"]
    assert client.get(url, headers=_bearer("invalid")).status_code == 401
    assert client.get("/changes").status_code == 401

    for row in store.pending_changes():
        store.acknowledge_change(row["container"], row["revision"])
    resource = store.import_media("private", "file.txt", BytesIO(b"file"), "alice")
    old = store.pending_changes()[0]
    store.rename_resource(resource, "renamed.txt")
    store.acknowledge_change("private", old["revision"])
    assert store.pending_changes()[0]["revision"] != old["revision"]
    assert client.get(url).json == anonymous
    assert client.get(url, headers=headers).json["revision"] != initial["revision"]

    store.acknowledge_change(**dict(store.pending_changes()[0]))
    store.transfer_resource(resource, "public", copy=True)
    assert [row["container"] for row in store.pending_changes()] == ["public"]
    store.acknowledge_change(**dict(store.pending_changes()[0]))
    store.transfer_resource(resource, "public", copy=False)
    assert {row["container"] for row in store.pending_changes()} == {"private", "public"}
    store.unassign("alice", "readers")
    assert client.get(url, headers=headers).json == client.get(url).json
    store.revoke_token("alice")
    assert client.get(url, headers=headers).status_code == 401


def test_live_changes_without_broker(tmp_path, backend):
    """Wake a waiting reader after a separate writer commits, even without MQTT."""
    store = Store(tmp_path)
    store.create("private")
    store.create_user("alice")
    store.create_profile("readers")
    store.assign("alice", "readers")
    store.allow("private", "readers")
    headers = _bearer(store.issue_token("alice"))
    app = create_app(store)
    events = app.extensions["container_events"]
    client = app.test_client()
    revision = client.get("/v1/catalog", headers=headers).headers["X-MediaMan-Revision"]
    url = "/v1/changes?since=" + revision
    writer = Store(tmp_path)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.get, url, headers=headers)
        with events.condition:
            assert events.condition.wait_for(lambda: events.generation > 0, timeout=2)
            generation = events.generation
        writer.create("hidden")
        with events.condition:
            assert events.condition.wait_for(lambda: events.generation > generation, timeout=2)
        assert not pending.done()
        writer.import_media("private", "note.txt", BytesIO(b"note"), "alice")
        response = pending.result(timeout=2)
        assert response.json["revision"] != revision
        assert set(response.json["containers"]) == {"private"}
        pending = pool.submit(client.get, "/v1/changes?since=" + response.json["revision"],
                              headers=headers)
        with events.condition:
            assert events.condition.wait_for(lambda: events.waiting, timeout=2)
        writer.unassign("alice", "readers")
        assert pending.result(timeout=2).json["containers"] == {}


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
    os.utime(source, (1704164645, 1704164645))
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
        "folders": [],
        "resources": [
            {"id": resource_id, "folder": "", "path": "private/notes.txt",
             "last_modified": "2024-01-02T03:04:05Z",
             "filename": "notes.txt", "media_type": "text/plain",
             "size": 12, "creator": "author", "description": "Notes for review"}
        ]
    }
    response = client.get(url, headers=headers)
    assert response.data == b"confidential"
    assert response.headers["Last-Modified"] == "Tue, 02 Jan 2024 03:04:05 GMT"
    files = json.loads(_run(tmp_path, "list-files", "private", "--json"))
    assert files[0]["last_modified"] == datetime.fromtimestamp(1704164645).astimezone().isoformat()
    assert client.get(base, headers=_bearer(other)).json == {"folders": [], "resources": []}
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


def test_folder_paths(tmp_path, backend):
    """Use the same visibility and streaming rules for paths and stable IDs."""
    store = Store(tmp_path)
    store.create("library")
    store.create("archive", public=True)
    store.create_user("alice")
    store.create_profile("editors")
    store.assign("alice", "editors")
    store.allow("library", "editors", upload=True, manage=True)
    token = store.issue_token("alice")
    headers = _bearer(token)
    client = create_app(store).test_client()
    base = "/v1/containers/library"
    listing = base + "/resources"
    for invalid in ("/photos", "photos/", "photos//2026", "photos/../drafts", ".", "a\\b", "a\n"):
        result = client.post(listing, headers=headers, data={
            "folder": invalid, "file": (BytesIO(b"bad"), "clip.txt"),
        })
        assert result.status_code == 400
    result = client.post(listing, headers=headers, data={
        "folder": "trips/Day 1", "file": (BytesIO(b"hello"), "clip.txt"),
    })
    assert result.status_code == 201
    resource_id = result.json["id"]
    direct = f"/v1/resources/{resource_id}"
    path = base + "/by-path/trips/Day%201/clip.txt"
    assert client.get(path).status_code == 401
    assert client.get(direct).status_code == 401
    assert client.get("/v1/resources/missing").status_code == 404
    assert client.get("/v1/catalog").json["containers"]["archive"]["folders"] == []
    info = client.get(listing, headers=headers).json
    assert info["folders"] == ["trips", "trips/Day 1"]
    assert info["resources"][0]["path"] == "library/trips/Day 1/clip.txt"
    catalog = client.get("/v1/catalog", headers=headers).json
    assert catalog["containers"]["library"]["folders"] == info["folders"]
    assert client.get(listing + "?folder=trips/Day%201", headers=headers).json == info
    assert client.get(listing + "?folder=", headers=headers).json["resources"] == []
    for url in (result.location, direct, path):
        response = client.get(url, headers={**headers, "Range": "bytes=1-3"})
        assert response.status_code == 206 and response.data == b"ell"
        assert response.headers["ETag"] == f'"{resource_id}"'
        assert client.head(url, headers=headers).content_length == 5
    assert _run(tmp_path, "move", resource_id, "library", "--folder", "review") == resource_id
    assert client.get(path, headers=headers).status_code == 404
    assert client.get(direct, headers=headers).data == b"hello"
    assert client.get(listing, headers=headers).json["folders"] == ["review"]
    assert _run(tmp_path, "move", resource_id, "archive", "--folder", "final") == resource_id
    assert client.get(direct).data == b"hello"
    public_path = "/v1/containers/archive/by-path/final/clip.txt"
    assert client.get(public_path).data == b"hello"
    store.import_media("archive", "clip.txt", BytesIO(b"other"), "alice", folder="final")
    assert client.get(public_path).status_code == 409
    assert client.get(direct).data == b"hello"
    store.rename_resource(resource_id, "renamed.txt")
    assert client.get(public_path).data == b"other"
    assert client.get(direct).data == b"hello"


def test_web_folders(tmp_path, backend):
    """Upload, filter and copy a resource within one container in the browser."""
    store = Store(tmp_path)
    store.create("library")
    store.create_user("alice")
    client = create_app(store, admin_key="test-admin").test_client()
    csrf = _web_login(client, "test-admin")
    result = client.post("/resources", data={
        "csrf": csrf, "container": "library", "creator": "alice",
        "folder": "drafts", "file": (BytesIO(b"hello"), "notes.txt"),
    })
    assert b"library/drafts/notes.txt" in client.get(result.location).data
    copied = client.post(result.location + "/transfer", data={
        "csrf": csrf, "container": "library", "action": "copy", "folder": "published",
    })
    assert copied.location != result.location
    page = client.get("/?container=library&folder=published").data
    assert b"library/published/notes.txt" in page and b"library/drafts" not in page
    assert copied.location.rsplit("/", 1)[-1].encode() in page
    modified = store.list_files("library")[0]["last_modified"]
    assert f'Modified <time datetime="{modified}">'.encode() in page
    assert b"UTC" not in page
    assert b"library/drafts" in client.get("/?q=drafts").data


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


def test_catalog_permissions(tmp_path, backend):
    """Keep discovery in sync with downloads, including empty containers and revocation."""
    client = create_app(tmp_path, admin_key="admin-key").test_client()
    _run(tmp_path, "user-add", "reader")
    _run(tmp_path, "user-add", "author")
    token = _run(tmp_path, "token", "reader")
    headers = _bearer(token)
    url = "/v1/catalog"
    assert client.get(url, headers=headers).json == {"username": "reader", "containers": {}}
    _run(tmp_path, "create", "public", "--public")
    for name in ("library", "drafts", "empty"):
        _run(tmp_path, "create", name)
    source = tmp_path / "notes.txt"
    source.write_text("notes")
    for name in ("library", "drafts", "public"):
        _run(tmp_path, "add", name, str(source), "--creator", "author")
    for profile in ("editors", "uploaders"):
        _run(tmp_path, "profile-add", profile)
        _run(tmp_path, "assign", "reader", profile)
    _run(tmp_path, "allow", "library", "editors", "--manage")
    _run(tmp_path, "allow", "library", "uploaders", "--upload")
    _run(tmp_path, "allow", "empty", "uploaders", "--upload")

    anonymous = client.get(url).json
    assert anonymous["username"] is None
    assert set(anonymous["containers"]) == {"public"}
    result = client.get(url, headers=headers).json
    assert result["username"] == "reader"
    containers = result["containers"]
    assert set(containers) == {"library", "public", "empty"}
    assert containers["empty"] == {
        "public": False, "upload": True, "manage": False, "folders": [], "resources": [],
    }
    assert containers["library"]["upload"] and containers["library"]["manage"]
    for name, info in containers.items():
        listing = client.get(f"/v1/containers/{name}/resources", headers=headers)
        assert info["resources"] == listing.json["resources"]
    _run(tmp_path, "unassign", "reader", "uploaders")
    updated = client.get(url, headers=headers).json["containers"]
    assert "empty" not in updated and not updated["library"]["upload"]
    _run(tmp_path, "revoke-token", "reader")
    for invalid in (headers, _bearer("admin-key"), {"Authorization": "Basic invalid"}):
        assert client.get(url, headers=invalid).status_code == 401


def test_local_list_commands(tmp_path, backend):
    """Report operator metadata and memberships without returning credentials."""
    _run(tmp_path, "user-add", "reader")
    token = _run(tmp_path, "token", "reader")
    _run(tmp_path, "profile-add", "reviewers")
    _run(tmp_path, "assign", "reader", "reviewers")
    _run(tmp_path, "create", "library")
    _run(tmp_path, "create", "empty")
    _run(tmp_path, "allow", "library", "reviewers")
    source = tmp_path / "notes.txt"
    source.write_text("notes")
    resource_id = _run(tmp_path, "add", "library", str(source), "--creator", "reader")
    assert _run(tmp_path, "list-users").splitlines()[-1].split() == [
        "reader", "yes", "no", "yes", "reviewers",
    ]
    assert _run(tmp_path, "list-profiles").splitlines()[-1].split() == ["reviewers", "reader"]
    containers = _run(tmp_path, "list-containers").splitlines()
    assert containers[2].split() == ["empty", "no", "-", "-", "-", "-"]
    assert containers[3].split() == ["library", "no", "reviewers", "reader", "no", "no"]
    table = _run(tmp_path, "list-files", "library")
    assert "library/notes.txt" in table and resource_id in table
    empty = _run(tmp_path, "list-files", "empty").splitlines()
    assert len(empty) == 2 and empty[0].startswith("Path")
    users = _run(tmp_path, "list-users", "--json")
    assert token not in users
    assert json.loads(users) == {
        "reader": {"active": True, "disabled": False, "creator": True, "profiles": ["reviewers"]},
    }
    assert json.loads(_run(tmp_path, "list-profiles", "--json")) == {"reviewers": ["reader"]}
    containers = json.loads(_run(tmp_path, "list-containers", "--json"))
    assert containers["empty"] == {"public": False, "profiles": {}}
    assert containers["library"]["profiles"]["reviewers"]["members"] == ["reader"]
    files = json.loads(_run(tmp_path, "list-files", "--json"))
    assert files == json.loads(_run(tmp_path, "list-files", "library", "--json"))
    assert files[0]["container"] == "library" and files[0]["id"] == resource_id
    assert json.loads(_run(tmp_path, "list-files", "empty", "--json")) == []
    entries = Store(tmp_path).transactions(limit=6)
    assert [entry["action"] for entry in entries] == [
        "list_files", "list_files", "list_files", "list_containers", "list_profiles", "list_users",
    ]
    assert entries[0]["container"] == "empty" and entries[0]["details"]["count"] == 0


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
    assert client.get(base, headers=headers).json == {"folders": [], "resources": []}
    _run(tmp_path, "assign", "reader", "reviewers")
    assert client.get(url, headers=headers).status_code == 200


def _legacy_catalog(tmp_path):
    with closing(sqlite3.connect(tmp_path / "catalog.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE containers (name TEXT PRIMARY KEY, public INTEGER NOT NULL);
            CREATE TABLE grants (container TEXT, client TEXT, digest BLOB,
                                 PRIMARY KEY (container, client));
            CREATE TABLE users (name TEXT PRIMARY KEY, digest BLOB UNIQUE);
            INSERT INTO users VALUES ('reader', NULL);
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
    entry = Store(tmp_path).transactions(resource_id="old")[0]
    assert entry["actor_kind"] == "legacy" and entry["actor"] == "app"
    assert json.loads(_run(tmp_path, "permissions", "library"))["legacy_clients"] == ["app"]
    changes = client.get("/v1/changes", headers=headers).json
    _run(tmp_path, "user-add", "author")
    source = tmp_path / "new.txt"
    source.write_bytes(b"new")
    new = _run(tmp_path, "add", "library", str(source), "--creator", "author", "--folder", "hidden")
    assert client.get(f"{base}/{new}", headers=headers).status_code == 404
    assert client.get("/v1/changes", headers=headers).json == changes
    listing = client.get(base, headers=headers).json
    assert listing["folders"] == []
    resources = listing["resources"]
    assert [item["id"] for item in resources] == ["old"]
    assert resources[0]["description"] == ""
    catalog = client.get("/v1/catalog", headers=headers).json
    assert catalog["username"] is None
    assert catalog["containers"]["library"]["resources"] == resources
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
        # Recreate the catalog before account controls and shared media.
        db.execute("ALTER TABLE users DROP COLUMN disabled")
        db.execute("DROP INDEX resources_by_path")
        db.execute("ALTER TABLE resources DROP COLUMN folder")
        for table in ("media_metadata", "media_chunks", "resource_media", "media_objects",
                      "container_permissions"):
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
    assert store.identify(digest) == "alice"
    with pytest.raises(PermissionError):
        store.user_upload("library", "note.txt", BytesIO(b"note"), digest)
    with pytest.raises(PermissionError):
        store.edit_description("old", "Updated", digest=digest)
    copied = _run(tmp_path, "copy", "old", "archive")
    assert _run(tmp_path, "move", "old", "archive") == "old"
    store.delete_resource("old")
    assert store.visible("archive", "", copied)[0]["modified"] == 123
    assert store.visible("archive", "")[0]["last_modified"] == "1970-01-01T00:02:03Z"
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
    source.set_user_disabled("alice", True)
    source.create_profile("readers")
    source.assign("bob", "readers")
    token = source.issue_token("bob")
    path = tmp_path / "document.txt"
    path.write_bytes(b"secret")
    resource_id = source.add("library", path, "alice", description="Private document",
                             folder="work/drafts")
    source.allow("library", "readers", manage=True, upload=True)
    copied = source.transfer_resource(resource_id, "archive", copy=True)
    image = Path(__file__).parents[1] / "mediaman/static/cover.webp"
    image_id = source.add("archive", image, "alice")
    metadata_path = f"/v1/resources/{image_id}/metadata"
    before = create_app(source).test_client().get(metadata_path).json
    path.unlink()
    # Migration must include access events still waiting for a catalog write.
    with source._connect() as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert create_app(source).test_client().get(f"/v1/resources/{copied}").data == b"secret"
    history = source.transactions()
    assert history[0]["action"] == "read_media"
    _run(tmp_path, "migrate-sqlite")
    assert Store(tmp_path).transactions()[1:] == history == source.transactions()
    assert Store(tmp_path).directory()["users"] == source.directory()["users"]
    digest = hashlib.sha256(token.encode()).digest()
    assert Store(tmp_path).container_access(digest)["library"]["can_upload"]
    client = create_app(tmp_path).test_client()
    url = f"/v1/containers/library/resources/{resource_id}"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=_bearer(token)).data == b"secret"
    assert client.get(f"/v1/containers/archive/resources/{copied}").data == b"secret"
    assert client.get(metadata_path).json == before
    with Store(tmp_path)._connect() as db:
        assert db.execute("SELECT count(*) FROM media_objects").fetchone()[0] == 2
    assert Store(tmp_path).visible("library", token)[0]["description"] == "Private document"
    assert Store(tmp_path).visible("library", token)[0]["path"] == "library/work/drafts/document.txt"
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
    assert target.directory()["users"]["reader"]["disabled"] is False
    assert source.read_bytes() == b"old"
    with closing(sqlite3.connect(tmp_path / "catalog.sqlite3")) as db:
        table = db.execute("SELECT name FROM sqlite_master WHERE name='media_objects'")
        assert table.fetchone() is None
    client = create_app(tmp_path).test_client()
    url = "/v1/containers/library/resources/old"
    assert client.get(url, headers=_bearer("legacy")).data == b"old"
