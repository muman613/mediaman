# MediaMan programmer guide

[Project overview](../README.md) · [User guide](user-guide.md)

MediaMan exposes an HTTP API for reading files and uploading to authorized containers. The operator manages users and permissions with the local CLI or browser. See the [private sharing exercise](user-guide.md#share-one-file-privately) for a working catalog and user token.

## Connect an application

The development origin is `http://127.0.0.1:8000`. For a remote service, use its HTTPS origin. Obtain the container name and, for private content, a token for the user on whose behalf your application is reading.

Send `Authorization: Bearer <token>` on **every** private request, including metadata lookups, HEAD, conditional requests and playback seeks. Keep tokens out of URLs, logs and source code. Public containers accept anonymous requests.

| Method and path | Successful response |
| --- | --- |
| `GET /health` | `200` with `{"status":"ok"}`. This checks the HTTP process. |
| `GET /v1/catalog` | `200` with the caller's username and all readable containers and files. |
| `GET /v1/directory` | `200` with the caller's account and memberships or the full administrator directory. |
| `GET /v1/changes` | `200` with the caller's current library revision and per-container revisions. |
| `GET /v1/transactions` | `200` with a JSON array of transaction records for the administrator. |
| `GET /v1/containers/{container}/resources` | `200` with a JSON object containing the visible resources. |
| `POST /v1/containers/{container}/resources` | `201` with the new resource ID and a `Location` header. |
| `GET /v1/containers/{container}/resources/{id}` | `200` for the complete file or `206` for a byte range. |
| `GET /v1/resources/{id}` | Read the file by its stable ID in its current container. |
| `DELETE /v1/resources/{id}` | Delete a file by ID with a user bearer token and management permission. |
| `GET /v1/resources/{id}/metadata` | Read the stored FFprobe report with the same access checks as the file. |
| `GET /v1/resources/{id}/thumbnail` | Get a JPEG preview with the same access checks as the original. |
| `GET /v1/containers/{container}/by-path/{relative_path}` | Read the file by its folder path and filename. |
| `HEAD /v1/containers/{container}/resources/{id}` | File headers without a response body. |

Each resource listing returns the visible set in folder, filename and ID order, without pagination. Pass `?folder=trips%2F2026` for files directly in that folder or `?folder=` for files at the root. The `folders` array lists all visible folder paths in the container, including ancestors, even with a filter.

The delete endpoint checks management permission in the resource's current container at the time of deletion. It returns 204 on success, 401 for a missing or invalid user token, 403 for insufficient permission and 404 for an unknown resource. The server logs the deletion once and retains shared media until the last reference is removed.

### Read transaction history

Send `GET /v1/transactions` with the server administrator key in the bearer header. The server returns 401 for missing or incorrect credentials, including user tokens, and when administrator access is disabled. A browser session alone grants access only to the HTML log.

The response lists the newest events first. Optional query parameters `actor` and `resource_id` match exact values. The resource filter matches both sides of a copy. Pass the last event's `id` as `before` to get the next page. The `limit` defaults to 50 and accepts 1 through 1000. An invalid limit returns 400.

Set `format=csv` to download `transactions.csv` with the same administrator key and filters. This format returns every matching row unless you supply a limit. An empty result contains only the header. The server records the export and row count after preparing the file.

### Discover containers

Send `GET /v1/catalog` with a user bearer token to discover containers without knowing their names. The response maps each readable container name to its visibility, effective upload and management rights, and [resource metadata](#resource-metadata). Empty containers are included.

```json
{
  "username": "bob",
  "containers": {
    "inbox": {"public": false, "upload": true, "manage": false, "folders": [], "resources": []}
  }
}
```

Anonymous requests return public containers with `username` set to `null`. Legacy application tokens also return `null` and can discover their granted container with only the files eligible for legacy access. An invalid or revoked credential returns 401.

### Read account and membership details

Send `GET /v1/directory` with an enabled user's bearer token. The `users` object maps the caller's username to account status, creator status and profile names. The `profiles` object maps each of the caller's profiles to a list containing only the caller. With the server administrator key, the same endpoint returns all accounts, profiles and members. Missing, invalid, revoked and legacy tokens and disabled accounts receive 401.

### Watch container changes

Read the `X-MediaMan-Revision` response header when fetching `GET /v1/catalog`. Send that value as `since` to `GET /v1/changes` with the same bearer token. Omit the token for public containers. The server checks current access on each request and returns 401 for a revoked token.

The response contains a library revision and a map of readable container names to revisions. Treat revisions as opaque strings. When the library revision changes, fetch the catalog again and use its new header. To watch a subset, compare the corresponding entries in the map. A missing entry means the caller no longer has access to that container.

The server holds a matching request for up to 20 seconds and returns as soon as the caller's library changes. While readers are waiting, each server process checks a single database revision every 100 milliseconds. It rechecks permissions after a commit and keeps waiting if the reader's view is unchanged. This works for CLI, browser and API writes independently of Mosquitto.

Start the next request immediately after a timeout. If the server returns an unchanged revision immediately because all waiting slots are busy, allow 250 milliseconds between requests. Omitting `since` returns the current map immediately.

Compose starts Mosquitto on an internal network. For a standalone server, set `MEDIAMAN_MQTT_HOST` to a trusted private broker and optionally set `MEDIAMAN_MQTT_PORT` (default 1883). The broker accepts anonymous connections on the private network. Use the HTTPS endpoint for user access.

MediaMan publishes to `mediaman/containers/<name>/changed` with QoS 1 and a JSON payload containing a `revision` string. Trusted services can subscribe to `mediaman/containers/+/changed` for all containers. The MQTT revision identifies the committed change. HTTP revisions also account for the reader's effective permissions.

Container creation, grant changes, imports, uploads, renames, description edits and deletions mark a container as changed. A move marks both containers and a copy marks the destination. The database keeps the latest pending revision per container until the broker acknowledges it. Rapid changes can share one notification and retries can deliver duplicates. Refresh from the catalog after reconnecting.

### Upload a resource

Send a multipart form with a `file` field, optional `folder` and plain-text `description` fields, and a current user bearer token, even for a public container. MediaMan derives the creator from the token. The user needs [upload permission](user-guide.md#share-a-container-with-a-profile) through a profile assigned to the container.

Use a relative folder path such as `projects/guides` or omit it for the container root. Each segment must be nonempty and printable. Leading, trailing and repeated slashes, backslashes, and segments named `.` or `..` return 400. Send the basename in the file part.

```bash
# Submit a file to an enabled inbox using the signed-in user's token.
curl -fsS -H "Authorization: Bearer $MEDIAMAN_TOKEN" -F 'file=@README.md' \
  --form-string 'folder=projects/guides' \
  --form-string 'description=MediaMan setup and usage' \
  http://127.0.0.1:8000/v1/containers/inbox/resources
```

The response body contains `{"id":"…","filename":"scene (2).mp4"}`. Uploads reserve the filename within the container and folder in the same transaction as the file. If `scene.mp4` already exists, the server uses the first available numbered name, starting with `scene (2).mp4`. The check includes files hidden from the uploader. Use the returned filename and ID. Follow the relative `Location` with the same token to read the file. A missing or invalid user token returns 401, an unavailable upload target returns 403, and a missing file or invalid filename returns 400.

### Select media from an application

On Linux, install `python -m pip install -e '.[picker]'` and run the following commands in a desktop session with GNOME Keyring. Set `MEDIAMAN_URL` for the default origin and `MEDIAMAN_CA_FILE` for a private CA, or pass `--url` and `--ca-file` to each command.

```bash
# Select up to three images in the order the caller will use them.
mediaman browser --pick input --kind image --limit 3 --extension .png --extension .jpg

# Choose a writable destination. The upload creates any new folders.
mediaman browser --pick output --filename scene.mp4 --location library/scenes
```

The PySide6 picker returns one JSON object on stdout. Cancel returns success with empty stdout. Input returns `{"server":"https://media.example","resources":[{"id":"…","filename":"frame.png"}]}`. Output returns `{"server":"https://media.example","container":"library","folder":"scenes","filename":"scene.mp4"}`. The user can unlock an existing token or connect and save a new one. Transfers read the token for that server from GNOME Keyring.

```bash
# Use the returned server, ID, container, folder and name in the transfer commands.
mediaman download --url https://media.example --progress RESOURCE_ID frame.png
mediaman upload --url https://media.example --progress --folder scenes --filename scene.mp4 library render.mp4
```

Download writes the file after all bytes arrive. Upload prints the server receipt on stdout. With `--progress`, each command reports `progress BYTES TOTAL` lines on stderr. A total of zero indicates an unknown or empty length. Wait for a successful exit before deleting temporary files.

The desktop browser requests previews for visible image and video tiles. The picker requests previews on selection. `GET /v1/resources/{id}/thumbnail` uses the regular resource authorization, including for cached previews. FFmpeg scales a supported raster image to fit 480 × 480 pixels or extracts a video midpoint frame up to 960 × 960 pixels. The response is JPEG. Unsupported, missing, hidden or undecodable resources return 404. Missing extraction tools and timeouts return 503.

### Resource metadata

```json
{
  "folders": ["trips", "trips/2026"],
  "resources": [
    {
      "id": "e0b25374f0d84bb6bd7c28b076db2e4f",
      "path": "library/trips/2026/clip.mp4",
      "last_modified": "2026-07-18T14:30:00Z",
      "folder": "trips/2026",
      "filename": "clip.mp4",
      "media_type": "video/mp4",
      "size": 1048576,
      "creator": "alice",
      "description": "A ferry approaching the dock",
      "properties": {
        "Format": "QuickTime / MP4",
        "Duration": "0:00:12.000",
        "Bitrate": "699.1 kb/s",
        "Tracks": 2,
        "Video": "h264 · 1280 × 720",
        "Audio": "aac · stereo · 48000 Hz"
      }
    }
  ]
}
```

The `path` joins the container, optional folder and filename. The root has an empty `folder` string. Each import produces a new ID, even for identical files. The `size` is in bytes. The `creator` is the registered user named by the operator during import, or `null` for older files. The `description` is an empty string when omitted. Media types come from the filename extension. Unknown types and filenames with a recognized compression encoding use `application/octet-stream`.

The `last_modified` field gives the media modification time in UTC in ISO 8601 format, with second precision. It matches the HTTP `Last-Modified` header. Local imports use the source file's modification time. Browser and API uploads use the time MediaMan received the file. Renames, moves and description edits preserve the timestamp. Copies share it with the original.

When FFprobe identifies a file, the optional `properties` object summarizes the container and the first video, image and audio streams. Its duration is formatted as hours, minutes, seconds and milliseconds. The track count includes all streams, including subtitles and attached pictures.

Request `GET /v1/resources/{id}/metadata` for the complete report. The response contains `id` and `ffprobe`, which is `null` when no report is available. The report retains FFprobe's `format`, `streams`, `programs`, `chapters` and, on supported versions, `stream_groups`. It includes tags, dispositions and side data. MediaMan removes the temporary filename. Duration values in the report use FFprobe's original units and types. A stream can have its own duration or a `DURATION` tag. Some streams provide neither.

### Request media bytes

For the example above, use either of these URLs. Percent-encode each path segment separately, keeping the slash separators. For a root file use `/v1/containers/library/by-path/clip.mp4`.

- `/v1/containers/library/by-path/trips/2026/clip.mp4`
- `/v1/resources/e0b25374f0d84bb6bd7c28b076db2e4f`

The ID URL follows moves and renames. The container-scoped ID URL continues to work while the resource stays in that container. All three support GET, HEAD, conditional requests and byte ranges. If several visible files share a path, use the ID to select a specific file.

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
        print(item["id"], item["path"], item["last_modified"], item["size"])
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
| `200` with `"resources":[]` | The caller can query the container and currently sees no matching files. |
| `401` with `WWW-Authenticate: Bearer realm="MediaMan"` | The private request lacks a valid token. Check the header or obtain a replacement. |
| `404` | The container or resource is unknown, the ID belongs to another container, or the resource is hidden. Refresh the listing and check the selected ID. |
| `405` | The route does not support the requested method. Use GET or HEAD for reads. |
| `409` | Multiple visible resources share the requested path. Fetch one by ID. |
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
| `container_changes` | Latest revision and pending MQTT publication flag per container |
| `library_revision` | Single revision updated with container and access changes to wake waiting readers |
| `container_permissions` | Container and profile pairs that grant read access and optional upload and management rights |
| `resources` | ID, container, relative folder, current filename, media type and size |
| `transaction_log` | UTC time, actor, action, resource snapshot, optional copy ID and JSON details |
| `resource_media` | One media reference per resource, shared by copies |
| `media_objects` | Media ID and modification time, including for empty files |
| `media_metadata` | Optional JSON summary and FFprobe report shared by all references to a media ID |
| `media_chunks` | Binary payloads keyed by media ID and starting byte offset |
| `video_posters` | Midpoint JPEGs generated on first request, or empty bytes for videos without a readable frame |
| `users` | Username, optional SHA-256 digest of the current random token and disabled flag |
| `profiles` | Named groups that receive read grants |
| `memberships` | User and profile pairs |
| `resource_creators` | One registered creator per new resource |
| `resource_descriptions` | Optional plain text keyed by resource ID |
| `read_permissions`, `manage_permissions`, `container_uploads` | Historical access records retained for older catalogs |
| `grants` | Existing application credentials scoped to a container for older resources |

Catalog writes append their log entry in the same database transaction. The log keeps names and IDs as snapshots without foreign keys. The HTTP response hook records reads and rejected requests separately, using the identity from the authorization query. It records the response before streaming and excludes health probes and static files. Application credentials and session values stay out of the log. See [Review the transaction log](user-guide.md#review-the-transaction-log).

If another SQLite writer holds the catalog lock, the response hook commits the event to `pending-audit.sqlite3` in the same directory. History queries, CSV exports and migration include pending events. The next successful access write or catalog opening merges them by ID into `transaction_log`. Keep both files together when [backing up SQLite](user-guide.md#backup-and-restore).

`Store.add`, `Store.import_media` and `Store.user_upload` accept optional `folder` and `description` keywords. Existing catalogs gain a `folder` column with an empty string for root files. Each import generates a UUID and writes the resource, creator, description and media in one transaction. The payload is split into 1 MiB chunks so imports and playback can use bounded memory. A failed import rolls back all rows. The [migration command](user-guide.md#migrate-to-postgresql) also accepts the older file-backed SQLite layout.

`Store.transfer_resource` updates a resource's container and folder for a move. A copy inserts a new resource and a reference to the existing media. The last deletion reclaims its chunks. The migration copies each shared media object once.

The administrator's **Users** menu calls `Store.set_user_disabled` to update the account and record the change in one transaction. Existing catalogs default to enabled users. Browser sessions, API queries and write permissions require an enabled account to resolve a user token.

The store checks the user's current profile memberships in the write transaction. Uploads require upload permission. Edits and deletions require management permission. Moves and copies require management permission at the source and upload permission at the destination. Administrators can manage every container.

`Store.visible` resolves the token and filters resources in one SQL statement. Its optional ID narrows the same query used for listings. A resource is readable when at least one condition holds.

- Its container is public.
- The enabled user belongs to a profile assigned to its container.
- A legacy application token matches the container and the resource predates creator tracking.

The query preserves the container row when no resources match. This lets the API distinguish an unknown container, a missing credential and an authenticated user with an empty result. It returns only metadata fields to the client. The content handler resolves conditional requests and byte ranges from metadata first. For a GET with a body, `Store.stream` fetches only the chunks intersecting the requested range. HEAD and 304 responses need no payload reads.

### Test a change

The [integration tests](../tests/test_server.py) use temporary catalogs, Click's command runner and Flask's test client. Run `python -m pytest -q` for the suite or `python -m pytest -q -k profile` for profile changes. To run the shared tests against PostgreSQL as well, set `MEDIAMAN_TEST_DATABASE_URL` to a dedicated test database. The test role needs permission to create schemas. Each PostgreSQL test creates and drops its own schema. Without that variable the suite runs SQLite tests and skips PostgreSQL migration tests.

For changes to access policy, verify the listing, full download, HEAD and range behavior together. Include an authenticated user with no grant, a user with overlapping profiles and a request after revocation.
