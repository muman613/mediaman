"""Expose the MediaMan catalog and file contents over HTTP."""

import atexit
import os
import secrets
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile

from flask import Flask, Response, abort, g, request, send_file, url_for
from werkzeug.exceptions import HTTPException

from .audit import ADMIN, Actor
from .events import ContainerEvents
from .poster import thumbnail
from .store import Store, _digest, folder_paths
from .web import register_web


def create_app(root: Path | Store, *, admin_key: str | None = None) -> Flask:
    """Create the HTTP API and browser interface for a configured catalog."""
    app = Flask(__name__)
    store = root if isinstance(root, Store) else Store(root)
    events = app.extensions["container_events"] = ContainerEvents(store)
    if events.client:
        atexit.register(events.close)
    admin_key = admin_key or os.getenv("MEDIAMAN_ADMIN_TOKEN")
    admin_digest = _digest(admin_key) if admin_key else None

    def bearer_token() -> str:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def visible(container: str | None, resource_id: str | None = None, *, path=None,
                include_report=False) -> list[dict]:
        """Apply the same permissions to listings, downloads, HEAD and ranges."""
        try:
            g.actor, matches = store.api_resources(
                container, bearer_token(), resource_id, path=path, include_report=include_report
            )
            return matches
        except LookupError:
            abort(404)
        except PermissionError:
            abort(401)

    @app.after_request
    def log_access(response: Response) -> Response:
        """Log authorized reads and rejected requests once, before streaming starts."""
        endpoint = request.endpoint
        # An audit database failure can itself cause a 500 during response processing.
        if endpoint in (None, "health", "static") or response.status_code == 500:
            return response
        # Repeated change checks are background traffic, not catalog reads.
        if endpoint in ("changes", "web.changes") and response.status_code == 200:
            return response
        if request.method == "OPTIONS" or (endpoint == "web.login" and request.method != "POST"):
            return response
        # Successful writes already have a record in the mutation's database transaction.
        if request.method in ("POST", "DELETE") and response.status_code < 400 and endpoint not in {
            "web.login", "web.logout",
        }:
            return response
        channel = "web" if request.blueprint == "web" else "api"
        actor = g.get("actor")
        if not actor and channel == "api" and bearer_token():
            username = store.identify(_digest(bearer_token()))
            if username:
                actor = Actor(username, "user", channel)
        if not actor:
            actor = Actor("Anonymous", "anonymous", channel)
        target = request.view_args or {}
        resource = g.get("resource")
        if not resource and "resource_id" in target:
            resource = {"id": target["resource_id"]}
        store.record_access(
            actor, g.get("action", endpoint.removeprefix("web.")),
            container=target.get("container"), resource=resource,
            method=request.method, status=response.status_code, **g.get("access_details", {}),
        )
        return response

    @app.after_request
    def protect_response(response: Response) -> Response:
        """Keep shared caches from serving media after access is revoked."""
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        if request.endpoint in ("web.media", "web.poster", "content", "content_by_path", "preview"):
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; object-src 'none'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'"
            )
        return response

    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> Response:
        """Return JSON while preserving protocol headers such as Content-Range."""
        response = error.get_response()
        if error.code == 401:
            response.headers["WWW-Authenticate"] = 'Bearer realm="MediaMan"'
        response.data = app.json.dumps({"error": error.name})
        response.content_type = "application/json"
        return response

    @app.get("/health")
    def health():
        """Report that the HTTP service is running."""
        return {"status": "ok"}

    def export_csv(**filters):
        """Prepare the complete attachment before sending headers or logging the export."""
        output = SpooledTemporaryFile(max_size=1024 * 1024)
        try:
            count = store.export_transactions(output, **filters)
            size = output.tell()
            output.seek(0)
            response = send_file(
                output, mimetype="text/csv", as_attachment=True, download_name="transactions.csv",
                conditional=False,
            )
            response.content_length = size
        except Exception:
            output.close()
            raise
        g.action = "export_transactions"
        g.access_details = {"count": count}
        return response

    def is_administrator():
        return bool(admin_digest and secrets.compare_digest(_digest(bearer_token()), admin_digest))

    @app.get("/v1/directory")
    def directory():
        """Limit account and membership details to the caller unless an administrator."""
        if is_administrator():
            g.actor = ADMIN._replace(channel="api")
            data = store.directory()
            return {"users": data["users"], "profiles": data["profiles"]}
        try:
            g.actor, result = store.account_directory(bearer_token())
        except PermissionError:
            abort(401)
        return result

    @app.get("/v1/transactions")
    def transactions():
        """Require the server's administrator key before reading any history."""
        if not is_administrator():
            abort(401)
        g.actor = ADMIN._replace(channel="api")
        format_name = request.args.get("format", "json")
        if format_name not in ("json", "csv"):
            abort(400)
        filters = {key: request.args.get(key, "") for key in ("actor", "resource_id", "before")}
        limit = request.args.get("limit")
        if limit is not None:
            if not (limit.isascii() and limit.isdecimal() and len(limit) <= 4 and 1 <= int(limit) <= 1000):
                abort(400)
            filters["limit"] = int(limit)
        if format_name == "csv":
            return export_csv(**filters)
        entries = store.transactions(**filters)
        g.access_details = {"count": len(entries)}
        return entries

    def catalog_token():
        """Distinguish an anonymous request from an invalid authorization header."""
        token = bearer_token()
        if not token and "Authorization" in request.headers:
            abort(401)
        return token

    @app.get("/v1/changes")
    def changes():
        """Report the caller's container revisions, optionally waiting for a change."""
        token = catalog_token()
        try:
            return events.changes(_digest(token) if token else b"", request.args.get("since"))
        except PermissionError:
            abort(401)

    @app.get("/v1/catalog")
    def catalog():
        """Show the caller's identity, readable containers and visible file metadata."""
        token = catalog_token()
        try:
            # Capture the cursor first so a concurrent write can only cause an extra refresh.
            state = store.change_state(_digest(token) if token else b"")
            g.actor, result = store.api_catalog(token)
        except PermissionError:
            abort(401)
        g.action = "list_catalog"
        g.access_details = {"containers": len(result["containers"])}
        return result, {"X-MediaMan-Revision": state["revision"]}

    @app.get("/v1/containers/<container>/resources")
    def resources(container: str):
        """List accessible resources with their metadata and descriptions."""
        matches = visible(container)
        folders = folder_paths(matches)
        if "folder" in request.args:
            folder = request.args["folder"]
            matches = [item for item in matches if item["folder"] == folder]
        g.action = "list_resources"
        g.access_details = {"count": len(matches)}
        return {"folders": folders, "resources": matches}

    @app.post("/v1/containers/<container>/resources")
    def upload(container: str):
        """Receive a multipart file under the authenticated user's identity."""
        digest = _digest(bearer_token())
        username = store.identify(digest)
        if not username:
            abort(401)
        g.actor = Actor(username, "user", "api")
        file = request.files.get("file")
        if not file or not file.filename:
            return {"error": "A file is required."}, 400
        g.resource = {"filename": file.filename}
        try:
            receipt = store.receive_upload(
                container, file.filename, file.stream, digest,
                description=request.form.get("description", ""),
                folder=request.form.get("folder", ""),
            )
        except PermissionError:
            abort(403)
        except ValueError as error:
            return {"error": str(error)}, 400
        g.resource = receipt
        return receipt, 201, {
            "Location": url_for("content", container=container, resource_id=receipt["id"])
        }

    @app.get("/v1/resources/<resource_id>/metadata")
    def metadata(resource_id):
        """Return the authorized resource's full report without reading media chunks."""
        matches = visible(None, resource_id, include_report=True)
        if not matches:
            abort(404)
        g.resource = matches[0]
        return {"id": resource_id, "ffprobe": g.resource.get("ffprobe")}

    @app.delete("/v1/resources/<resource_id>")
    def delete_resource(resource_id):
        """Recheck the user's management grant in the transaction that deletes the resource."""
        digest = _digest(bearer_token())
        username = store.identify(digest)
        if not username:
            abort(401)
        g.actor = Actor(username, "user", "api")
        try:
            store.delete_resource(resource_id, digest=digest, actor=g.actor)
        except PermissionError:
            abort(403)
        except ValueError:
            abort(404)
        return "", 204

    @app.get("/v1/resources/<resource_id>/thumbnail")
    def preview(resource_id):
        """Authorize each preview, even when its JPEG is already cached."""
        matches = visible(None, resource_id)
        if not matches:
            abort(404)
        g.resource = matches[0]
        return thumbnail(store, g.resource)

    @app.get("/v1/resources/<resource_id>")
    @app.get("/v1/containers/<container>/resources/<resource_id>")
    def content(resource_id: str, container: str | None = None):
        """Stream a file by ID, optionally requiring its current container."""
        matches = visible(container, resource_id)
        if not matches:
            abort(404)
        return serve_media(matches[0])

    @app.get("/v1/containers/<container>/by-path/<path:path>")
    def content_by_path(container: str, path: str):
        """Stream a unique visible path and require an ID for ambiguous names."""
        matches = visible(container, path=path)
        if not matches:
            abort(404)
        if len(matches) > 1:
            return {"error": "Multiple resources match this path. Use a resource ID."}, 409
        return serve_media(matches[0])

    def serve_media(resource, download=False):
        """Handle ranges and validators after the calling route authorizes the file."""
        g.resource = resource
        g.action = "download" if download else "read_media"
        media_type = resource["media_type"]
        if request.endpoint == "web.media" and not download:
            # Display text formats as plain text, including HTML and Markdown.
            if media_type.startswith("text/"):
                media_type = "text/plain"
        inline = media_type.startswith(("audio/", "video/")) or media_type in {
            "text/plain", "application/pdf"
        }
        if request.endpoint == "web.media" and media_type.startswith("image/"):
            inline = True
        # Let Flask format the filename and disposition. Werkzeug handles the
        # HTTP preconditions and range before any media bytes are requested.
        response = send_file(
            BytesIO(),
            mimetype=media_type,
            download_name=resource["filename"],
            as_attachment=download or not inline,
            etag=resource["id"],
            last_modified=resource["modified"],
            conditional=False,
        )
        size = resource["size"]
        response.content_length = size
        response.make_conditional(request, accept_ranges=True, complete_length=size)
        if response.status_code == 206:
            g.access_details = {"range": response.headers["Content-Range"]}
        if response.status_code == 412:
            response.content_length = 0
        elif request.method == "GET" and response.status_code in (200, 206) and size:
            start = response.content_range.start or 0
            response.response = store.stream(resource["id"], start, response.content_length)
        return response

    register_web(app, store, serve_media, admin_digest, export_csv)
    return app
