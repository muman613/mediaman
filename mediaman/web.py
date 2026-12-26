"""Serve the MediaMan browser, user uploads and administrative forms."""

import os
import re
import secrets
import sqlite3
import subprocess
from datetime import timedelta

import psycopg2
from flask import (
    Blueprint, Response, abort, flash, g, redirect, render_template, request, session, url_for,
)

from .poster import midpoint_jpeg
from .store import _digest

_MEDIA_TYPES = {
    "video": "Video", "audio": "Audio", "image": "Image",
    "document": "Document", "file": "Other",
}


def _kind(media_type):
    category = media_type.split("/", 1)[0]
    if category in ("video", "audio", "image"):
        return category
    if category == "text" or media_type.startswith((
        "application/pdf", "application/msword", "application/vnd.ms-",
        "application/vnd.openxmlformats-officedocument", "application/vnd.oasis.opendocument",
    )):
        return "document"
    return "file"


def _size(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024


def _name(field):
    value = request.form.get(field, "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise ValueError(
            "Use 1–64 letters, digits, hyphens or underscores, starting with a letter or digit."
        )
    return value


def register_web(app, store, serve_media, admin_key):
    """Register the signed browser session, library and management routes."""
    web = Blueprint("web", __name__)
    admin_key = admin_key or os.getenv("MEDIAMAN_ADMIN_TOKEN")
    app.config.update(
        SECRET_KEY=os.getenv("MEDIAMAN_SESSION_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_NAME="mediaman_session",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    app.jinja_env.filters["size"] = _size
    app.jinja_env.filters["kind"] = _kind

    @web.before_request
    def authenticate():
        """Validate all form submissions and recheck reader credentials on every request."""
        if request.method == "POST":
            csrf = request.form.get("csrf", "")
            if not csrf.isascii() or not secrets.compare_digest(csrf, session.get("csrf", "-")):
                abort(403)
        if request.endpoint == "web.login":
            return None

        g.admin = bool(admin_key and session.get("admin") == _digest(admin_key).hex())
        g.digest = bytes.fromhex(session.get("reader", ""))
        g.username = "Administrator" if g.admin else store.identify(g.digest)
        if not g.username:
            session.clear()
            if request.method == "POST" or request.endpoint in ("web.media", "web.poster"):
                abort(401)
            return redirect(url_for("web.login"))
        if not g.admin and request.endpoint not in {
            "web.library", "web.detail", "web.media", "web.poster", "web.logout", "web.upload",
            "web.edit_description", "web.delete", "web.transfer",
        }:
            abort(403)
        return None

    @web.route("/login", methods=["GET", "POST"])
    def login():
        """Accept a server administrator key or a registered user's token."""
        error = None
        if request.method == "POST":
            token = request.form.get("token", "").strip()
            digest = _digest(token)
            if admin_key and secrets.compare_digest(digest, _digest(admin_key)):
                identity = {"admin": digest.hex()}
            elif store.identify(digest):
                identity = {"reader": digest.hex()}
            else:
                identity = None
            if identity:
                session.clear()
                session.update(identity, csrf=secrets.token_urlsafe(32), permanent=True)
                return redirect(url_for("web.library"), code=303)
            error = "This key or token is invalid. Check it and try again."
        session.setdefault("csrf", secrets.token_urlsafe(32))
        return render_template("login.html", error=error)

    @web.post("/logout")
    def logout():
        """Clear the current browser session."""
        session.clear()
        return redirect(url_for("web.login"), code=303)

    def container_options(directory=None):
        """Return the containers available for browsing and for adding resources."""
        if g.admin:
            containers = (directory or store.directory())["containers"]
            return containers, containers.copy()
        access = store.container_access(g.digest)
        containers = {name: rights["public"] for name, rights in access.items()}
        targets = {name: containers[name] for name, rights in access.items() if rights["can_upload"]}
        return containers, targets

    @web.get("/")
    def library():
        """Browse authorized resources with search, type and container filters."""
        resources = store.browse(g.digest, admin=g.admin)
        directory = store.directory() if g.admin else {}
        containers, targets = container_options(directory)
        search = request.args.get("q", "").strip()
        category = request.args.get("type", "")
        container = request.args.get("container", "")
        matches = [
            r for r in resources
            if (not container or r["container"] == container)
            and (not category or _kind(r["media_type"]) == category)
            and search.casefold() in r["filename"].casefold()
        ]
        return render_template(
            "library.html", resources=matches, types=_MEDIA_TYPES, search=search,
            category=category, container=container, containers=containers,
            users=directory.get("users", {}),
            upload_targets=targets,
        )

    def resource_for_browser(resource_id):
        matches = store.browse(g.digest, admin=g.admin, resource_id=resource_id)
        if not matches:
            abort(404)
        return matches[0]

    @web.get("/resources/<resource_id>")
    def detail(resource_id):
        """Display the resource and the actions allowed by the user's profiles."""
        resource = resource_for_browser(resource_id)
        targets = {}
        if g.admin or resource["can_manage"]:
            _, targets = container_options()
            targets.pop(resource["container"], None)
        return render_template("detail.html", resource=resource, targets=targets)

    @web.get("/media/<resource_id>")
    def media(resource_id):
        """Authorize each media request, including playback seeks and downloads."""
        return serve_media(resource_for_browser(resource_id), download="download" in request.args)

    @web.get("/media/<resource_id>/poster")
    def poster(resource_id):
        """Serve a video still under the same access rules as playback."""
        resource = resource_for_browser(resource_id)
        if _kind(resource["media_type"]) != "video":
            abort(404)
        jpeg = store.video_poster(resource_id)
        if jpeg is None:
            try:
                jpeg = midpoint_jpeg(store.stream(resource_id, 0, resource["size"]))
            except (OSError, subprocess.TimeoutExpired):
                abort(503)
            try:
                store.cache_video_poster(resource_id, jpeg)
            except psycopg2.errors.ForeignKeyViolation:
                # A concurrent deletion can commit while PostgreSQL checks the key.
                abort(404)
        if not jpeg:
            abort(404)
        return Response(jpeg, mimetype="image/jpeg")

    @web.get("/users", defaults={"section": "users"})
    @web.get("/profiles", defaults={"section": "profiles"})
    @web.get("/containers", defaults={"section": "containers"})
    def directory(section):
        """Show the selected administrative directory."""
        return render_template("directory.html", section=section, **store.directory())

    @web.post("/users")
    def add_user():
        """Register a reader account."""
        store.create_user(_name("username"))
        return saved("User created.", "directory", section="users")

    @web.post("/profiles")
    def add_profile():
        """Create an empty access profile."""
        store.create_profile(_name("profile"))
        return saved("Profile created.", "directory", section="profiles")

    @web.post("/containers")
    def add_container():
        """Create a private or explicitly public container."""
        store.create(_name("container"), request.form.get("visibility") == "public")
        return saved("Container created.", "directory", section="containers")

    @web.post("/containers/<container>/permissions")
    def permission(container):
        """Set or withdraw a profile's permissions for the whole container."""
        profile = _name("profile")
        if request.form.get("remove"):
            store.deny(container, profile)
        else:
            store.allow(
                container, profile, upload=request.form.get("upload") == "1",
                manage=request.form.get("manage") == "1",
            )
        return saved("Permissions updated.", "directory", section="containers")

    @web.post("/users/<username>/membership")
    def membership(username):
        """Add or remove a reader's membership in one profile."""
        profile = _name("profile")
        if request.form.get("remove"):
            store.unassign(username, profile)
        else:
            store.assign(username, profile)
        return saved("Membership updated.", "directory", section="users")

    @web.post("/users/<username>/delete")
    def delete_user(username):
        """Delete an account with no retained creator records."""
        store.delete_user(username)
        return saved("User deleted.", "directory", section="users")

    @web.post("/users/<username>/token")
    def token(username):
        """Issue a token once or revoke the active credential."""
        if request.form.get("revoke"):
            store.revoke_token(username)
            return saved("Token revoked.", "directory", section="users")
        return render_template("token.html", username=username, token=store.issue_token(username))

    @web.post("/resources")
    def upload():
        """Import a file as the signed-in user or the administrator's chosen creator."""
        file = request.files.get("file")
        if not file or not file.filename:
            raise ValueError("Select a file to upload.")
        container = _name("container")
        description = request.form.get("description", "")
        if g.admin:
            resource_id = store.import_media(
                container, file.filename, file.stream, _name("creator"), description=description
            )
        else:
            try:
                resource_id = store.user_upload(
                    container, file.filename, file.stream, g.digest, description=description
                )
            except PermissionError:
                abort(403)
        return saved("Resource uploaded.", "detail", resource_id=resource_id)

    @web.post("/resources/<resource_id>/description")
    def edit_description(resource_id):
        """Save a description for a resource the signed-in user can manage."""
        try:
            store.edit_description(
                resource_id, request.form["description"], digest=None if g.admin else g.digest
            )
        except PermissionError:
            abort(403)
        return saved("Description updated.", "detail", resource_id=resource_id)

    @web.post("/resources/<resource_id>/transfer")
    def transfer(resource_id):
        """Move or copy a resource to an authorized destination container."""
        action = request.form.get("action")
        if action not in ("move", "copy"):
            abort(400)
        try:
            target_id = store.transfer_resource(
                resource_id, _name("container"), copy=action == "copy",
                digest=None if g.admin else g.digest,
            )
        except PermissionError:
            abort(403)
        message = "Resource copied." if action == "copy" else "Resource moved."
        return saved(message, "detail", resource_id=target_id)

    @web.post("/resources/<resource_id>/delete")
    def delete(resource_id):
        """Delete an explicitly confirmed resource and its associated data."""
        try:
            store.delete_resource(resource_id, digest=None if g.admin else g.digest)
        except PermissionError:
            abort(403)
        return saved("Resource deleted.", "library")

    def saved(message, endpoint, **values):
        flash(message)
        return redirect(url_for("web." + endpoint, **values), code=303)

    @web.errorhandler(ValueError)
    @web.errorhandler(sqlite3.IntegrityError)
    @web.errorhandler(psycopg2.IntegrityError)
    def invalid(error):
        """Describe validation failures without exposing database details."""
        if isinstance(error, ValueError):
            message = str(error)
        else:
            message = "This entry already exists or a referenced item is missing."
        return render_template("error.html", message=message), 400

    app.register_blueprint(web)
