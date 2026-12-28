"""Read MediaMan catalogs and stream authenticated downloads over HTTP."""

import http.client
import json
import shutil
import ssl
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
                    timeout=10):
    """Read a single server response without forwarding credentials on redirects."""
    origin = urlsplit(server_origin(url, require_tls=administrator or require_tls))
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
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status == 401:
            raise AccessDenied("MediaMan returned HTTP 401. Check your token and reconnect.")
        if response.status != 200:
            raise click.ClickException(f"MediaMan returned HTTP {response.status} {response.reason}")
        yield response
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise click.ClickException(f"Could not read the MediaMan server: {error}") from error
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


def save_response(response, output, description):
    """Publish a private file only after the entire download has succeeded."""
    with NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            shutil.copyfileobj(response, temporary)
            if response.length:
                raise click.ClickException(f"Incomplete {description}.")
            temporary.close()
            path.replace(output)
        finally:
            path.unlink(missing_ok=True)


def download_resource(url, token, resource_id, output, *, ca_file=None):
    """Retrieve a file by stable ID, even when several files share a path."""
    path = "/v1/resources/" + quote(resource_id, safe="")
    with server_response(url, path, token, ca_file=ca_file, require_tls=True) as response:
        save_response(response, output, "file download")
