"""Read MediaMan catalogs and stream authenticated transfers over HTTP."""

import http.client
import json
import ssl
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlsplit

import click


class AccessDenied(click.ClickException):
    """The server rejected the current credential."""


def server_origin(url, *, require_tls=False):
    """Validate an origin and normalize equivalent addresses for credential lookup."""
    try:
        origin = urlsplit(url)
        port = origin.port
    except ValueError:
        raise click.BadParameter("Check the server address and port.", param_hint="--url") from None
    if (origin.scheme not in ("http", "https") or not origin.hostname
            or origin.username is not None or origin.path not in ("", "/")
            or origin.query or origin.fragment or port == 0
            or any(char.isspace() or ord(char) < 32 for char in url)):
        raise click.BadParameter("Use an HTTP or HTTPS server origin.", param_hint="--url")
    if require_tls and origin.scheme == "http" and origin.hostname not in {
        "localhost", "127.0.0.1", "::1",
    }:
        raise click.BadParameter("Use HTTPS for remote access.", param_hint="--url")
    host = origin.hostname
    if ":" in host:
        host = f"[{host}]"
    if port and port != (443 if origin.scheme == "https" else 80):
        host += f":{port}"
    return f"{origin.scheme}://{host}"


@contextmanager
def server_response(url, path, token, *, administrator=False, ca_file=None, require_tls=False,
                    timeout=10, upload=None, progress=None, method="GET"):
    """Read a single server response without forwarding credentials on redirects."""
    origin = urlsplit(server_origin(url, require_tls=bool(token) or administrator or require_tls))
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    connect = http.client.HTTPSConnection if origin.scheme == "https" else http.client.HTTPConnection
    connection = None
    try:
        options = {}
        if ca_file and origin.scheme == "https":
            options["context"] = ssl.create_default_context(cafile=ca_file)
        connection = connect(origin.hostname, origin.port, timeout=timeout, **options)
        if upload is None:
            connection.request(method, path, headers=headers)
        else:
            source, folder, filename = upload
            boundary = uuid.uuid4().hex
            if not filename.isprintable() or any(char in filename for char in "/\\"):
                raise ValueError("Choose a printable filename without a path.")
            if "\r" in folder or "\n" in folder:
                raise ValueError("Invalid folder.")
            quoted = filename.replace('"', "%22")
            prefix = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="folder"\r\n\r\n{folder}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{quoted}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n'
            ).encode()
            suffix = f"\r\n--{boundary}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            size = source.stat().st_size
            headers["Content-Length"] = str(len(prefix) + size + len(suffix))
            with source.open("rb") as stream:
                def body():
                    yield prefix
                    yield from _chunks(stream, size, progress, "file upload")
                    yield suffix

                connection.request("POST", path, body(), headers)
        response = connection.getresponse()
        if response.status == 401:
            raise AccessDenied("MediaMan returned HTTP 401. Check your token and reconnect.")
        expected = 201 if upload else 204 if method == "DELETE" else 200
        if response.status != expected:
            raise click.ClickException(f"MediaMan returned HTTP {response.status} {response.reason}")
        yield response
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise click.ClickException(f"MediaMan transfer failed: {error}") from error
    finally:
        if connection is not None:
            connection.close()


def read_catalog(url, token, *, ca_file=None, require_tls=False, include_revision=False):
    """Fetch readable containers and convert modification times to local time."""
    with server_response(url, "/v1/catalog", token, ca_file=ca_file, require_tls=require_tls) as response:
        result = json.load(response)
        if include_revision:
            result["revision"] = response.getheader("X-MediaMan-Revision")
    for container in result["containers"].values():
        localize_file_times(container["resources"])
    return result


def library_changed(url, token, revision, *, ca_file=None):
    """Wait for a change to the authenticated catalog on the same HTTPS origin."""
    path = "/v1/changes?since=" + quote(revision, safe="")
    with server_response(url, path, token, ca_file=ca_file, require_tls=True, timeout=30) as response:
        return json.load(response)["revision"] != revision


def localize_file_times(files):
    """Display file times with the client's local offset for each instant."""
    for item in files:
        timestamp = item.get("last_modified")
        if timestamp:
            modified = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            item["last_modified"] = modified.astimezone().isoformat()


def _chunks(stream, total, progress, description):
    """Report bytes after each chunk has been consumed by the destination."""
    transferred = 0
    if progress:
        progress(0, total)
    while chunk := stream.read(256 * 1024):
        yield chunk
        transferred += len(chunk)
        if progress:
            progress(transferred, total)
    if total is not None and transferred != total:
        raise click.ClickException(f"Incomplete {description}.")


def save_response(response, output, description, *, progress=None):
    """Publish a private file only after the entire download has succeeded."""
    with NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            for chunk in _chunks(response, response.length, progress, description):
                temporary.write(chunk)
            temporary.close()
            path.replace(output)
        finally:
            path.unlink(missing_ok=True)


def download_resource(url, token, resource_id, output, *, ca_file=None, progress=None):
    """Retrieve a file by stable ID, even when several files share a path."""
    path = "/v1/resources/" + quote(resource_id, safe="")
    with server_response(url, path, token, ca_file=ca_file, require_tls=True) as response:
        save_response(response, output, "file download", progress=progress)


def delete_resource(url, token, resource_id, *, ca_file=None):
    """Delete a resource by ID using the current user's management grant."""
    path = "/v1/resources/" + quote(resource_id, safe="")
    with server_response(url, path, token, ca_file=ca_file, require_tls=True, method="DELETE"):
        return


def read_thumbnail(url, token, resource_id, *, ca_file=None):
    """Read only a bounded JPEG preview, using the same access checks as the original."""
    path = "/v1/resources/" + quote(resource_id, safe="") + "/thumbnail"
    with server_response(url, path, token, ca_file=ca_file, require_tls=True, timeout=60) as response:
        data = response.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise click.ClickException("MediaMan preview is too large.")
        return data


def upload_resource(url, token, container, source, *, folder="", filename=None, ca_file=None, progress=None):
    """Stream a file to a writable container and return the server-assigned name and ID."""
    path = "/v1/containers/" + quote(container, safe="") + "/resources"
    with server_response(url, path, token, ca_file=ca_file, require_tls=True, timeout=120,
                         upload=(source, folder, filename or source.name), progress=progress) as response:
        receipt = json.load(response)
        if not isinstance(receipt, dict) or not all(
                isinstance(receipt.get(key), str) and receipt[key] for key in ("id", "filename")):
            raise click.ClickException("MediaMan returned an invalid upload receipt.")
        return receipt
