"""Expose the MediaMan catalog and file contents over HTTP."""

from io import BytesIO
from pathlib import Path

from flask import Flask, Response, abort, request, send_file, url_for
from werkzeug.exceptions import HTTPException

from .store import Store, _digest
from .web import register_web


def create_app(root: Path | Store, *, admin_key: str | None = None) -> Flask:
    """Create the HTTP API and browser interface for a configured catalog."""
    app = Flask(__name__)
    store = root if isinstance(root, Store) else Store(root)

    def bearer_token() -> str:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def visible(container: str, resource_id: str | None = None) -> list[dict]:
        """Apply the same permissions to listings, downloads, HEAD and ranges."""
        try:
            return store.visible(container, bearer_token(), resource_id)
        except LookupError:
            abort(404)
        except PermissionError:
            abort(401)

    @app.after_request
    def protect_response(response: Response) -> Response:
        """Keep shared caches from serving media after access is revoked."""
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        if request.endpoint in ("web.media", "web.poster", "content"):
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

    @app.get("/v1/containers/<container>/resources")
    def resources(container: str):
        """List accessible resources with their metadata and descriptions."""
        return {"resources": visible(container)}

    @app.post("/v1/containers/<container>/resources")
    def upload(container: str):
        """Receive a multipart file under the authenticated user's identity."""
        digest = _digest(bearer_token())
        if not store.identify(digest):
            abort(401)
        file = request.files.get("file")
        if not file or not file.filename:
            return {"error": "A file is required."}, 400
        try:
            resource_id = store.user_upload(
                container, file.filename, file.stream, digest,
                description=request.form.get("description", ""),
            )
        except PermissionError:
            abort(403)
        except ValueError as error:
            return {"error": str(error)}, 400
        return {"id": resource_id}, 201, {
            "Location": url_for("content", container=container, resource_id=resource_id)
        }

    @app.get("/v1/containers/<container>/resources/<resource_id>")
    def content(container: str, resource_id: str):
        """Stream a file with conditional requests and single byte-range support."""
        matches = visible(container, resource_id)
        if not matches:
            abort(404)
        resource = matches[0]

        return serve_media(resource)

    def serve_media(resource, download=False):
        """Handle ranges and validators after the calling route authorizes the file."""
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
        if response.status_code == 412:
            response.content_length = 0
        elif request.method == "GET" and response.status_code in (200, 206) and size:
            start = response.content_range.start or 0
            response.response = store.stream(resource["id"], start, response.content_length)
        return response

    register_web(app, store, serve_media, admin_key)
    return app
