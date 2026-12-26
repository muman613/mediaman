# MediaMan programmer guide

[Project overview](../README.md) · [User guide](user-guide.md)

MediaMan exposes an HTTP API for reading files and uploading to authorized containers. The operator manages users and permissions with the local CLI or browser. See the [private sharing exercise](user-guide.md#share-one-file-privately) for a working catalog and user token.

## Connect an application

The development origin is `http://127.0.0.1:8000`. For a remote service, use its HTTPS origin. Obtain the container name and, for private content, a token for the user on whose behalf your application is reading.

Send `Authorization: Bearer <token>` on **every** private request, including metadata lookups, HEAD, conditional requests and playback seeks. Keep tokens out of URLs, logs and source code. Public containers accept anonymous requests.

| Method and path | Successful response |
| --- | --- |
| `GET /health` | `200` with `{"status":"ok"}`. This checks the HTTP process. |
| `GET /v1/containers/{container}/resources` | `200` with a JSON object containing the visible resources. |
| `POST /v1/containers/{container}/resources` | `201` with the new resource ID and a `Location` header. |
| `GET /v1/containers/{container}/resources/{id}` | `200` for the complete file or `206` for a byte range. |
| `HEAD /v1/containers/{container}/resources/{id}` | File headers without a response body. |

Use the operator-provided container name. Each listing returns the full visible set in filename and ID order, without pagination.

### Upload a resource

Send a multipart form with a `file` field, an optional plain-text `description` and a current user bearer token, even for a public container. MediaMan derives the creator from the token. The user needs [upload permission](user-guide.md#share-a-container-with-a-profile) through a profile assigned to the container.

```bash
# Submit a file to an enabled inbox using the signed-in user's token.
curl -fsS -H "Authorization: Bearer $MEDIAMAN_TOKEN" -F 'file=@README.md' \
  --form-string 'description=MediaMan setup and usage' \
  http://127.0.0.1:8000/v1/containers/inbox/resources
```

The response body contains `{"id":"…"}`. Follow the relative `Location` with the same token to read the file. A missing or invalid user token returns 401, an unavailable upload target returns 403, and a missing file or invalid filename returns 400.

### Resource metadata

```json
{
  "resources": [
    {
      "id": "e0b25374f0d84bb6bd7c28b076db2e4f",
      "filename": "clip.mp4",
      "media_type": "video/mp4",
      "size": 1048576,
      "creator": "alice",
      "description": "A ferry approaching the dock"
    }
  ]
}
```

Use the opaque string `id` with its container name to fetch bytes. Names can repeat. Each import produces a new ID, even for identical files. The `size` is in bytes. The `creator` is the registered user named by the operator during import, or `null` for older files. The `description` is an empty string when omitted. Media types come from the filename extension. Unknown types and filenames with a recognized compression encoding use `application/octet-stream`.

### Request media bytes

A successful file response includes `Content-Type`, `Content-Length`, `Content-Disposition` and an `ETag`. Audio, video, plain text and PDF use inline disposition. Other files use attachment disposition. The server sends the imported bytes directly.

For seeking, send one byte range per request. Offsets start at zero and both endpoints are inclusive. For the example file above, a request with `Range: bytes=0-1023` returns `206 Partial Content`, `Content-Range: bytes 0-1023/1048576` and 1,024 bytes. Use `bytes=1024-` for the remainder. A range starting at or beyond the end of a nonempty file returns `416` with the total length in `Content-Range`.

Use the ETag exactly as returned, including its quotes, in an `If-None-Match` header on a full GET. An authorized request with a matching tag can return `304` without a body. Permission checks run before conditional handling. Responses carry `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`.

### Python client example

Run this with Python 3.10 or newer while the [exercise server](user-guide.md#share-one-file-privately) is running, before withdrawing the grant. In the same Bash session, run `export MEDIAMAN_TOKEN="$token"`. The example uses only the standard library. It lists resources and reads at most 1,024 bytes of the first nonempty file.

```python
"""List visible MediaMan resources and read a short preview."""

import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE = "http://127.0.0.1:8000/v1/containers/library/resources"


def preview() -> None:
    """Fetch the first nonempty resource's initial bytes with the user's token."""
    headers = {"Authorization": f"Bearer {os.environ['MEDIAMAN_TOKEN']}"}
    with urlopen(Request(BASE, headers=headers), timeout=10) as response:
        resources = json.load(response)["resources"]

    for item in resources:
        print(item["id"], item["filename"], item["size"])
    first = next((item for item in resources if item["size"] > 0), None)
    if first is None:
        return

    end = min(1024, first["size"]) - 1
    headers["Range"] = f"bytes=0-{end}"
    request = Request(f"{BASE}/{first['id']}", headers=headers)
    with urlopen(request, timeout=10) as response:
        if response.status != 206:
            raise RuntimeError("Expected partial content")
        print(response.headers["Content-Range"], len(response.read(1024)))


if __name__ == "__main__":
    try:
        preview()
    except HTTPError as error:
        raise SystemExit(f"MediaMan returned HTTP {error.code}") from error
```

After running the example, clear the exported credential with `unset MEDIAMAN_TOKEN`. For large files, consume the response in chunks and close it when playback stops.

### Handle access changes and errors

HTTP errors use a JSON object with an `error` string, such as `{"error":"Not Found"}`. Use the status code for control flow. HEAD responses have no body.

| Result | Meaning and client action |
| --- | --- |
| `200` with `{"resources":[]}` | The caller can query the container and currently sees no files. |
| `401` with `WWW-Authenticate: Bearer realm="MediaMan"` | The private request lacks a valid token. Check the header or obtain a replacement. |
| `404` | The container or resource is unknown, the ID belongs to another container, or the resource is hidden. Refresh the listing and check the selected ID. |
| `405` | The route does not support the requested method. Use GET or HEAD for reads. |
| `416` | The requested range is unsatisfiable. Check the size and correct the offsets. |

A profile change affects the next request. A response already streaming can finish. Treat a listing as a snapshot and handle a later 404 even when the ID came from that listing.

## Develop the server

From the repository root, use a Python 3.10+ virtual environment.

```bash
# Install the editable package and test runner, then run the integration suite.
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest
```

The installed `mediaman` command and `python -m mediaman` both call `mediaman.cli.main`. The [CLI](../mediaman/cli.py) validates names, selects the database and calls the store. The [HTTP application](../mediaman/api.py) uses Flask to parse requests and stream authorized files. The [store](../mediaman/store.py) owns the shared schema, credentials, access rules and file imports.

The [web blueprint](../mediaman/web.py) renders [templates](../mediaman/templates/) and serves the library at `/`. Browser sessions use signed cookies and a per-session form token for POST requests. A reader session stores a token digest and checks it against the database on each request. `Store.browse` uses the same visibility query as the API across all containers. Administrators can browse all resources and submit management forms. The API continues to require its own bearer header for private files.

### Application factory

The [Raspberry Pi deployment](raspberry-pi.md) runs `mediaman.wsgi:app` under Gunicorn. Caddy handles HTTPS and forwards requests over the Compose network. The container uses SQLite and stores the catalog in a named volume.

For WSGI deployments, set `MEDIAMAN_ADMIN_TOKEN` to a strong random secret to enable administrator sign-in. Without it, the application factory allows reader sign-in only. Set a separate random `MEDIAMAN_SESSION_KEY` shared by all workers to keep sessions valid across requests. The factory otherwise generates a signing key per process. Browser cookies require HTTPS by default. The loopback development command enables local HTTP and generates an administrator key when none is configured.

Call `mediaman.api.create_app(root)` with a `pathlib.Path` for the data directory. The factory initializes the selected database. It also accepts an initialized `Store`. For example, a WSGI entry module can expose this object.

```python
"""Expose the MediaMan WSGI application for a configured catalog."""

import os
from pathlib import Path

from mediaman.api import create_app

app = create_app(Path(os.getenv("MEDIAMAN_DATA_DIR", "~/.local/share/mediaman")))
```

The factory defaults to PostgreSQL using `MEDIAMAN_DATABASE_URL` or `postgresql:///mediaman`. Set `MEDIAMAN_BACKEND=sqlite` to use the directory argument for `catalog.sqlite3`. For remote use, run the object under a production WSGI server behind HTTPS. Forward the authorization and range headers and keep the database and any legacy files outside public file trees.

### Storage and access decisions

Each operation opens a database connection. PostgreSQL uses psycopg2 and SQLite enforces foreign keys during normal operations and validates them after a schema upgrade. Both use the same schema with `BYTEA` for PostgreSQL and `BLOB` for SQLite. Schema initialization and legacy SQLite upgrades run in a transaction.

| Table | Purpose |
| --- | --- |
| `containers` | Container name and public flag |
| `container_permissions` | Container and profile pairs that grant read access and optional upload and management rights |
| `resources` | ID, container, original filename, media type and size |
| `resource_media` | One media reference per resource, shared by copies |
| `media_objects` | Media ID and modification time, including for empty files |
| `media_chunks` | Binary payloads keyed by media ID and starting byte offset |
| `video_posters` | Midpoint JPEGs generated on first request, or empty bytes for videos without a readable frame |
| `users` | Username and SHA-256 digest of the current random token, or null |
| `profiles` | Named groups that receive read grants |
| `memberships` | User and profile pairs |
| `resource_creators` | One registered creator per new resource |
| `resource_descriptions` | Optional plain text keyed by resource ID |
| `read_permissions`, `manage_permissions`, `container_uploads` | Historical access records retained for older catalogs |
| `grants` | Existing application credentials scoped to a container for older resources |

`Store.add`, `Store.import_media` and `Store.user_upload` accept an optional `description` keyword. Each import generates a UUID and writes the resource, creator, description and media in one transaction. The payload is split into 1 MiB chunks so imports and playback can use bounded memory. A failed import rolls back all rows. The [migration command](user-guide.md#migrate-to-postgresql) also accepts the older file-backed SQLite layout.

`Store.transfer_resource` updates a resource's container for a move. A copy inserts a new resource and a reference to the existing media. The last deletion reclaims its chunks. The migration copies each shared media object once.

The store checks the user's current profile memberships in the write transaction. Uploads require upload permission. Edits and deletions require management permission. Moves and copies require management permission at the source and upload permission at the destination. Administrators can manage every container.

`Store.visible` resolves the token and filters resources in one SQL statement. Its optional ID narrows the same query used for listings. A resource is readable when at least one condition holds.

- Its container is public.
- The user belongs to a profile assigned to its container.
- A legacy application token matches the container and the resource predates creator tracking.

The query preserves the container row when no resources match. This lets the API distinguish an unknown container, a missing credential and an authenticated user with an empty result. It returns only metadata fields to the client. The content handler resolves conditional requests and byte ranges from metadata first. For a GET with a body, `Store.stream` fetches only the chunks intersecting the requested range. HEAD and 304 responses need no payload reads.

### Test a change

The [integration tests](../tests/test_server.py) use temporary catalogs, Click's command runner and Flask's test client. Run `python -m pytest -q` for the suite or `python -m pytest -q -k profile` for profile changes. To run the shared tests against PostgreSQL as well, set `MEDIAMAN_TEST_DATABASE_URL` to a dedicated test database. The test role needs permission to create schemas. Each PostgreSQL test creates and drops its own schema. Without that variable the suite runs SQLite tests and skips PostgreSQL migration tests.

For changes to access policy, verify the listing, full download, HEAD and range behavior together. Include an authenticated user with no grant, a user with overlapping profiles and a request after revocation.
