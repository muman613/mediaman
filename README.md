# MediaMan

- [User guide](docs/user-guide.md) for installing the server, sharing files, managing permissions and troubleshooting.
- [Programmer guide](docs/programmer-guide.md) for the HTTP API, Python client, server architecture and tests.
- [Raspberry Pi deployment](docs/raspberry-pi.md) for Docker Compose and private HTTPS on a local network.

MediaMan serves video, audio, text, documents and other files to applications. Operators can manage users, profiles and resources in the web interface or use the local CLI. Users can upload files through the browser or REST API when their profile grants upload access to a container.

## Open the web interface

After [installing MediaMan](#development-setup), run `mediaman --backend sqlite serve` for a local SQLite catalog or `mediaman serve` for the default PostgreSQL database. Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/) and enter the administrator key printed in the terminal. Readers sign in with their own user tokens. See the [web walkthrough](docs/user-guide.md#use-the-web-interface).

Install the PySide6 desktop tools with `python -m pip install -e '.[picker]'`. To explore a remote library with a user token, run `mediaman browser --url https://media.home.arpa`. The [desktop client](docs/user-guide.md#browse-with-the-desktop-client) displays thumbnails, opens read-only copies and lets you download files.

For application integration on Linux, the [PySide6 picker](docs/programmer-guide.md#select-media-from-an-application) previews images and video stills, selects inputs or writable destinations, and uses the MediaMan token in GNOME Keyring.

HTTP gives applications standard clients, conditional requests and byte ranges for seeking in media. The development server listens on loopback. For remote access, run the Flask application behind a production WSGI server and an HTTPS endpoint to protect bearer tokens and content in transit.

## Database setup

**PostgreSQL is the default.** MediaMan stores media bytes, metadata and permissions in the same database. Create a PostgreSQL database named `mediaman` for the account running the CLI and server. MediaMan connects to `postgresql:///mediaman` by default. Set `MEDIAMAN_DATABASE_URL` to use a different PostgreSQL connection. The account needs permission to create tables in its schema.

For a local SQLite catalog, set `MEDIAMAN_BACKEND=sqlite` or pass `--backend sqlite` before each subcommand. SQLite stores the catalog and media in `catalog.sqlite3` under `~/.local/share/mediaman`. Use `MEDIAMAN_DATA_DIR` or `--data-dir PATH` to change the directory.

To copy existing SQLite data into an empty PostgreSQL catalog, follow the [migration instructions](docs/user-guide.md#migrate-to-postgresql).

## Development setup

Use Python 3.10 or newer. From the project directory, run the following commands in Bash.

```bash
# Install the editable project and its test dependencies.
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest
```

## List files, containers and users

With the server running, use a current user token to see the username, readable containers, upload and management rights, and file metadata. The CLI defaults to `http://127.0.0.1:8000`. Set `MEDIAMAN_URL` to your server's HTTPS origin for remote access. Omit the token for public files.

```bash
# Use an existing token without rotating it.
MEDIAMAN_TOKEN="$token" mediaman catalog
```

Local operators can query the entire catalog with the same database settings as the server.

```bash
# Inspect the local directory, then list all files or just one container.
mediaman list-users
mediaman list-profiles
mediaman list-containers
mediaman list-files
mediaman list-files library
mediaman permissions library
```

See the [listing and download examples](docs/user-guide.md#list-containers-and-files).

## Try a private container

Run this example once in a fresh Bash session with the virtual environment active. The example uses a temporary catalog and serves this README as a document.

```bash
# Use a temporary SQLite database for this example.
export MEDIAMAN_BACKEND=sqlite
# Alice imports a document. Bob receives access through the reviewers profile.
export MEDIAMAN_DATA_DIR="$(mktemp -d)"
mediaman create library
mediaman user-add alice
mediaman user-add bob
mediaman profile-add reviewers
mediaman assign bob reviewers
resource_id=$(mediaman add library README.md --creator alice --description "MediaMan setup and usage")
mediaman allow library reviewers
mediaman permissions library
token=$(mediaman token bob)
base=http://127.0.0.1:8000/v1/containers/library/resources

# Start the development server in the background for these requests.
mediaman serve &
server_pid=$!
curl --retry 5 --retry-connrefused --fail --silent --show-error http://127.0.0.1:8000/health

# List metadata, then request the first 32 bytes of the document.
curl -fsS -H "Authorization: Bearer $token" "$base"
curl -fsS -H "Authorization: Bearer $token" -H 'Range: bytes=0-31' "$base/$resource_id"

# Withdraw the profile grant and verify that Bob's token can no longer read the file.
mediaman deny library reviewers
curl -sS -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $token" "$base/$resource_id"
kill "$server_pid"
unset MEDIAMAN_BACKEND MEDIAMAN_DATA_DIR token
```

Each import returns a new immutable resource ID. Media types are inferred from filenames. Use `--description` to attach optional plain text and `--folder trips/2026` to place the file in a [nested folder](docs/user-guide.md#folders-and-paths).

## Permissions

Containers are private by default. Run `mediaman create clips --public` to allow anonymous reads of every resource in that container. User, profile and container names start with an ASCII letter or digit and may contain up to 64 letters, digits, underscores or hyphens.

Assign users to profiles and grant each profile access to containers. Every assigned profile can read the container. Users combine rights from all their profiles. The creator recorded with `--creator` identifies the importer.

In **Containers**, open **Permissions** to grant upload and editing rights. The equivalent command is `mediaman allow CONTAINER PROFILE --upload --manage`. Omit both flags for read-only access. Use `mediaman permissions CONTAINER` to inspect the grants, `mediaman unassign USER PROFILE` to remove a membership or `mediaman deny CONTAINER PROFILE` to withdraw a grant.

The resource page offers **Move or copy** when the user can edit the source and upload to the destination. Administrators can use any container. The CLI commands are `mediaman move RESOURCE_ID CONTAINER` and `mediaman copy RESOURCE_ID CONTAINER`. Both accept `--folder`. Copies get a new ID and share the original media bytes. The destination's permissions apply immediately.

The CLI prints a token only when issuing it. Store it as an application secret. The catalog stores a hash. Running `mediaman token USER` again replaces the previous token. Use `mediaman revoke-token USER` to invalidate it while retaining the user's memberships and creator records.

Resources imported before creator tracking have a null creator. Old application tokens retain access to those files only. Use `mediaman allow CONTAINER PROFILE` to share the container with users and `mediaman revoke CONTAINER CLIENT` to retire an old token.

## Application API

| Request | Response |
| --- | --- |
| `GET /health` | JSON service status |
| `GET /v1/catalog` | Caller username and readable containers with effective rights and file metadata. |
| `GET /v1/changes?since={revision}` | [Container changes](docs/programmer-guide.md#watch-container-changes) for the caller. Returns as soon as the caller's library changes. |
| `GET /v1/transactions` | [Transaction history](docs/user-guide.md#review-the-transaction-log) with the administrator key as a bearer token. |
| `GET /v1/containers/{container}/resources` | Lists visible `folders` and `resources` with each file's full `path`, `id` and UTC `last_modified` timestamp. |
| `POST /v1/containers/{container}/resources` | Upload a multipart `file` with optional `folder` and `description` using a user bearer token. Returns 201 with the new ID and unique filename. |
| `GET /v1/resources/{id}` | File bytes by ID across containers. |
| `GET /v1/resources/{id}/thumbnail` | Authorized JPEG preview for a raster image or a video midpoint. |
| `GET /v1/containers/{container}/by-path/{folder}/{filename}` | File bytes by path. Omit the folder for root files. Duplicate visible paths return 409. |
| `GET /v1/containers/{container}/resources/{id}` | File bytes with content type, filename and ETag |
| `HEAD /v1/containers/{container}/resources/{id}` | File headers without the body |

For private containers, send `Authorization: Bearer <token>` on each request. A missing or invalid token returns HTTP 401. Unknown containers, unknown resources and resources hidden from the authenticated user return 404. A valid single byte range returns 206 and an unsatisfiable range returns 416.

The application factory is `mediaman.api.create_app(root)`, where `root` is a Python `pathlib.Path` for the SQLite data directory. PostgreSQL uses the configured connection URL.
