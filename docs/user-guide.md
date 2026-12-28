# MediaMan user guide

[Project overview](../README.md) · [Programmer guide](programmer-guide.md)

Use MediaMan to share video, audio, text and documents with applications. A **resource** is one imported file. A **container** groups files under a name. A **profile** lets you grant a group of users access to selected files.

The operator can manage the catalog in a browser or with the `mediaman` commands. If you only need to read files, ask the operator for the server address and your user token. Use the browser library or [read a file with curl](#read-a-file).

## Install the tools

Use Python 3.10 or newer and a Bash terminal. The examples use `curl`. For video previews, install FFmpeg with `ffmpeg` and `ffprobe` on your PATH. The Docker image includes both tools. From the project directory, create a virtual environment and install MediaMan.

```bash
# Install MediaMan in this project's environment.
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
mediaman --help
```

In a new terminal, return to the project directory and run `source .venv/bin/activate` before using the CLI.

## Set a server for the current directory

Create `.mediaman.conf` in the directory where you run the client. For a Raspberry Pi with a private certificate, use the HTTPS address on its certificate and the path to the trusted root certificate.

```ini
url = https://192.168.1.50
ca_file = ~/.config/mediaman/raspi4b-dev.crt
```

Each setting is optional. Relative certificate paths start in the current directory. The client also accepts `MEDIAMAN_URL` and `MEDIAMAN_CA_FILE` as keys. Command-line options take precedence over environment variables, followed by the file and built-in defaults.

The browser, picker, anonymous catalog, transfers and `list-*` commands with `--keyring` use these settings. For example, run `mediaman list-files --keyring` to use the saved token for the configured server.

When using `MEDIAMAN_TOKEN` or running `mediaman transactions`, specify the server with `--url` or `MEDIAMAN_URL` if the directory file sets a URL. For HTTPS, also specify any private CA with `--ca-file` or `MEDIAMAN_CA_FILE`. This keeps a directory file from choosing the destination or certificate for those credentials. The default loopback server works without extra settings. Remote authenticated requests require HTTPS.

## Browse with the desktop client

Install the PySide6 browser and picker with `python -m pip install -e '.[picker]'` from the project directory. The desktop client uses the server's HTTP API and needs no local catalog.

```bash
# Open the desktop client for a local development server.
mediaman browser

# For a Raspberry Pi with a private HTTPS certificate, use its trusted root certificate.
mediaman browser --url https://192.168.1.50 --ca-file mediaman-root.crt
```

Use the address on the server's certificate. For the Pi, follow the [certificate verification steps](raspberry-pi.md#verify-the-certificate-and-sign-in) first. If your computer already trusts the certificate, omit `--ca-file`. Remote connections require HTTPS.

Enter your user token and choose **Connect**. You can also prefill the server and token with `MEDIAMAN_URL` and `MEDIAMAN_TOKEN`. The client keeps the session token in memory until you sign out or close the window. On Linux, you can [save a token in GNOME Keyring](#save-a-token-in-gnome-keyring).

Double-click a container or folder tile to open it, or select a folder in the tree. Use **Up** or Backspace to go back one level. Hover over a folder to see how many folders and files it contains directly.

The browser shows thumbnails for images and videos when the server can generate them. Hover over a file to see its path, size, creator, modification time, description and available media properties. If two files share a path, check their IDs to distinguish them.

Double-click a file to download a read-only copy to a private directory under `/tmp` and open it with your desktop's default application. MediaMan removes these copies when you sign out or close the browser.

Right-click a file and choose **Download** to save a permanent copy. The browser remembers the last successful download directory across sessions. With **Edit & delete** permission, the menu also offers **Delete**. Check the path and ID before confirming removal from the server.

The desktop client updates the library automatically when a readable container changes. It keeps your current folder open and returns to **All containers** if the folder disappears or you lose access. You can also choose **Refresh** to check immediately.

For the PySide6 picker used by Venice AI Video, choose **Unlock & connect** to use a saved token, or enter the token and choose **Connect and save**. Select a file to see its image or video preview. Check inputs in the order you want them and choose **Use selected**. For an upload, choose a writable container, enter a folder and filename, then select **Choose destination**. [Picker and transfer commands](programmer-guide.md#select-media-from-an-application)

### Save a token in GNOME Keyring

The `picker` extra includes GNOME Keyring support on Linux. Start GNOME Keyring in your desktop session.

1. In the desktop client, enter the server and user token. Select **Save in GNOME Keyring**, then **Connect**. MediaMan verifies the token with that server before saving it.
2. The first time, choose a nonempty password in the GNOME prompt for **MediaMan Access Tokens**. MediaMan locks the collection after each operation.
3. To reconnect, enter the same server address and select **Unlock & connect**. Enter the keyring password in the system prompt. MediaMan retrieves the token directly and keeps the token field empty.

Each server has one saved token. Saving a replacement overwrites that server's previous token. **Sign out** clears the active session and keeps the saved token. To remove it, select **Forget token** on the sign-in screen and confirm the server address. This removes the local copy. To revoke access on the server, use the account controls.

## Use the web interface

Start the server with `mediaman --backend sqlite serve` for SQLite or `mediaman serve` for PostgreSQL. Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/). For a different port, update the address to match `--port`. The administrator key appears in the terminal at startup unless the operator configured `MEDIAMAN_ADMIN_TOKEN`. A generated key lasts until the server stops. Keep this key private because it gives access to every file and account.

### Share a container with a profile

1. Sign in with the administrator key. In **Containers**, choose **Create container** and leave visibility set to **Private**.
2. In **Users**, add a creator and a reader. In **Profiles**, create a profile such as `reviewers`.
3. Back in **Users**, select **Manage** beside the reader, choose the profile and select **Assign profile**. Open **Manage** again, select **Issue token** and copy it for the reader. A replacement invalidates the old token.
4. In **Library**, select **Upload resource**, choose a file, container and creator, then upload. You can describe the image or file in **Description**. The resource page shows the description. For images, the description also serves as alternative text.
5. In **Containers**, open **Permissions** beside the container. Choose the profile and select **Grant access**. Every member can now read all resources in that container.

Check **Upload** to let members add resources, including to an empty container. Check **Edit & delete** to let them rename resources, change descriptions, delete resources and transfer them to another container. Select **Save** to change an existing grant or **Remove** to withdraw it. A user's rights combine all their profiles. Public containers allow anyone to read.

### Temporarily disable a user

Sign in with the administrator key and open **Users**. Select **Manage** beside the user, then **Disable access**. On the next request, MediaMan blocks sign-in, existing browser sessions and authenticated API access for that account. Public files remain available to anyone.

Only the administrator can restore access. Open **Manage** for the disabled user and select **Enable access**. The user keeps their token, profile memberships and creator records. If the browser returned to the sign-in page, the user can sign in with the same token.

### Folders and paths

In **Upload resource**, enter a folder such as `trips/2026` to place `clip.mp4` at `library/trips/2026/clip.mp4`. Leave **Folder** blank to put the file at `library/clip.mp4`. Existing files start at the root.

Folders appear when you add files and disappear when the last file in that branch is removed. Permissions apply to the whole container. In **Library**, select a container to see its folder filter. Choose a folder to see files directly inside it. Both library views and the resource page show the full path, ID and last modified time in your browser’s time zone.

If the folder already contains `clip.mp4`, a web or API upload uses the first available numbered name, such as `clip (2).mp4`. Each folder has its own sequence.

For a local import, run `mediaman add library clip.mp4 --creator alice --folder trips/2026`. Use `mediaman list-files library` to see the paths, IDs and modification times. Both `list-files` and `catalog` use the time zone of the computer running the CLI and include the offset for the date shown. Local imports use the source file's modification time. Browser and API uploads use the upload time.

### Inspect media properties

Open a resource in the web library and look below the preview for **Media properties**. The page shows the detected format, duration, bitrate and track count. Each track has its own details, including video dimensions and frame rate or audio channels and sample rate. When available, the page also shows track lengths, languages and encoder tags. Expand **Full FFprobe report** for the original fields, including chapter and stream data.

MediaMan runs `ffprobe` on imports and uploads. Install FFmpeg on the machine running the import or server. The Docker image includes it. Files remain usable when the tool is missing or cannot identify the content. MediaMan limits inspection to standalone formats such as MP4, Matroska, WAV and PNG. Copies share the report and renaming a file preserves it.

To inspect existing files, run `mediaman index-metadata` with the same database settings as your server. The command checks objects without reports and skips those already indexed. It uses temporary disk space for one file at a time. The desktop browser, picker, `list-files` and `catalog` show a shorter summary.

### Rename a resource

Open the resource, select **Rename**, enter the new filename and select **Save filename**. The CLI equivalent is `mediaman rename RESOURCE_ID NEW_FILENAME`. The resource keeps its ID and content. MediaMan uses the new extension to determine the media type.

### Move or copy a resource

Open a resource and choose **Move or copy**. Select a destination container and enter a folder, or leave it blank for the root. You can choose a different folder in the same container. You need **Edit & delete** in the source container and **Upload** in the destination. Administrators can use any container.

**Move** keeps the ID and changes the path. **Copy** creates a new ID with the same creator, filename and description. Each description can then be edited independently. Both entries share the same media bytes. Deleting an entry removes its media only when it was the last reference. The destination's permissions apply to the transferred resource.

The administrator can also run `mediaman move RESOURCE_ID CONTAINER` or `mediaman copy RESOURCE_ID CONTAINER`. Both commands accept `--folder trips/2026` and print the resulting ID.

### Browse and preview resources

Sign in with your user token. The library shows public files and resources in containers assigned to your profiles. Search by path or filename, filter by container, folder or type, or switch between grid and list views. Select a file to preview it or download it. Preview support depends on the browser and format. Use the sign-out button beside your name when finished.

The web library refreshes automatically when a readable container changes. During a search or upload, it displays **Library changed** beside the resource count so you can finish your work before choosing **Refresh**.

The library and video player show a still from halfway through the video. MediaMan generates it on first view and saves it for later visits. The library shows a video icon if a still is unavailable.

## Share one file privately

This exercise uses a temporary catalog. Run the blocks in order in the same terminal. Alice imports files into two private containers. Bob gets access to one container.

```bash
# Keep the exercise separate from your usual catalog.
export MEDIAMAN_BACKEND=sqlite
export MEDIAMAN_DATA_DIR="$(mktemp -d)"
mediaman create library
mediaman create drafts
mediaman user-add alice
mediaman user-add bob
mediaman profile-add reviewers
mediaman assign bob reviewers

# Save the IDs printed by each import and share only the first file.
shared=$(mediaman add library README.md --creator alice --description "MediaMan setup and usage")
draft=$(mediaman add drafts docs/user-guide.md --creator alice)
mediaman allow library reviewers
mediaman permissions library
```

The report shows `"public": false` and lists Bob under `reviewers`. The draft is in a separate container. The operator supplies the name of a registered user as creator for each import.

```bash
# Issue Bob's token and start the local development server.
token=$(mediaman token bob)
mediaman serve &
server_pid=$!
curl --retry 5 --retry-connrefused -fsS http://127.0.0.1:8000/health
```

A running server returns `{"status":"ok"}`. The token belongs to Bob. Keep it private and give it only to the application acting for him. Issuing a new token for Bob immediately invalidates the previous one.

## List containers and files

Use `mediaman catalog` from any machine with the CLI installed. It contacts the server over HTTP and needs only the server address and your existing token. In the exercise, the server runs at the default address and `token` holds Bob's token.

```bash
# Discover everything Bob can read without knowing the container names.
MEDIAMAN_TOKEN="$token" mediaman catalog

# Request the same JSON with curl.
curl -fsS -H "Authorization: Bearer $token" http://127.0.0.1:8000/v1/catalog
```

For a remote server, pass `--url https://media.example.org` or set `MEDIAMAN_URL` to its HTTPS origin. Run `mediaman catalog` with `MEDIAMAN_TOKEN` unset to see public containers and files.

To use a [saved GNOME Keyring token](#save-a-token-in-gnome-keyring), pass `--keyring` with the same server address you used to save the token. This option takes precedence over `MEDIAMAN_TOKEN`. For a Pi with private HTTPS, supply the trusted root certificate with `--ca-file` or `MEDIAMAN_CA_FILE`.

```bash
mediaman catalog --keyring --url https://192.168.1.50 --ca-file mediaman-root.crt
```

The exercise returns `username` of `bob` and one entry under `containers` named `library`. Its `resources` list contains `README.md` with `alice` as the creator. Both `upload` and `manage` are false. Each readable container appears even when its list is empty. Use the container name and resource ID to download a file.

## Read a file

For the exercise, use the token already in the shell. For a separate session, set `token` to the value supplied by your operator and choose an output path with `output=./downloaded-file`. Replace the host and container in `base` with the values you received. Use an HTTPS address for remote connections.

```bash
# List the files available to this user.
base=http://127.0.0.1:8000/v1/containers/library/resources
curl -fsS -H "Authorization: Bearer $token" "$base"
```

The response contains a `folders` array and a `resources` array. Each entry has an `id`, full `path`, UTC `last_modified` timestamp, relative `folder`, `filename`, `media_type`, byte `size`, `creator` and `description`. Bob sees only `README.md`. In a separate session, set `shared` to the ID from this list. The exercise already stored it in `shared`.

```bash
# Save the document under a new name and preview its first 32 bytes.
curl -fsS -H "Authorization: Bearer $token" "$base/$shared" -o "${output:-$MEDIAMAN_DATA_DIR/copy.md}"
curl -fsS -H "Authorization: Bearer $token" -H 'Range: bytes=0-31' "$base/$shared"
```

For a public container, omit the authorization header. You can also use `/v1/resources/$shared` on the same server to follow the file by ID after a move, or `/v1/containers/library/by-path/README.md` to read the file by its current path. If multiple visible resources share a path, the server returns 409. Use the ID to choose a specific file.

## Change access

Each profile can have different rights in different containers. The creator field records attribution. A creator needs a profile grant to read private files or make changes.

Choose the action that matches the change you need.

| Goal | Command |
| --- | --- |
| Add a user to a team | `mediaman assign USER PROFILE` |
| Remove one user's access through that team | `mediaman unassign USER PROFILE` |
| Set a profile's access to read only | `mediaman allow CONTAINER PROFILE` |
| Allow reading and uploading | `mediaman allow CONTAINER PROFILE --upload` |
| Allow reading, editing, deleting and transfers out | `mediaman allow CONTAINER PROFILE --manage` |
| Grant all rights | `mediaman allow CONTAINER PROFILE --upload --manage` |
| Withdraw a profile's access | `mediaman deny CONTAINER PROFILE` |
| Inspect visibility, profiles and members | `mediaman permissions CONTAINER` |
| Replace a lost or exposed token | `mediaman token USER` |
| Invalidate the current token across all containers | `mediaman revoke-token USER` |

Changes take effect on the next request. A transfer already in progress can finish. Revoking a token preserves memberships and creator records. If you issue a replacement, the user regains access through those records.

Finish the exercise by withdrawing the grant and trying the same token again.

```bash
# Bob loses access to the shared file and still cannot read the draft.
mediaman deny library reviewers
for url in "$base/$shared" "http://127.0.0.1:8000/v1/containers/drafts/resources/$draft"; do
    curl -sS -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $token" "$url"
done

# Stop the exercise server and clear the temporary settings.
kill "$server_pid"
unset token MEDIAMAN_BACKEND MEDIAMAN_DATA_DIR
```

Both requests return `404`. The exercise database remains in the temporary directory. For a foreground server started with `mediaman serve`, press Ctrl+C to stop it.

## Manage your catalog

Use the same database settings for the CLI and the server. MediaMan stores the imported bytes, resource metadata, users, permissions and transaction log together.

### Review the transaction log

Sign in with the administrator key and select **Transactions**. The newest events appear first in UTC. Filter by an exact actor name or resource ID, or select **View transactions** on a resource page. A copy appears in the history of both IDs. History remains available after deletion.

The log records uploads, renames, description changes, transfers, deletions, account and permission changes, and access to the catalog and media. Each listing records its scope and count. A media request records the HTTP status and any served byte range. Playback can generate several requests. These events record the response before streaming begins, so they indicate access rather than a completed download.

The actor is the signed-in user, the shared web administrator, the local OS account, a legacy client or an anonymous visitor. For an administrator upload or local import, the creator field identifies the person credited for the file. MediaMan starts recording activity when the updated application first opens the catalog.

Run `mediaman transactions` to request the latest 50 entries as JSON from the running server. Enter the administrator key at the hidden prompt or set `MEDIAMAN_ADMIN_TOKEN` in the CLI environment. The server checks the same key as the browser. User tokens, including those with **Edit & delete** permission, cannot read the log.

The CLI connects to `http://127.0.0.1:8000` by default. For a remote server, pass `--url https://media.example.org` or set `MEDIAMAN_URL` to its HTTPS origin. Only loopback addresses support HTTP for this command.

Use `--actor NAME`, `--resource-id ID` or both to filter. Use `--before TRANSACTION_ID` with the last entry's `id` to see older events. Set `--limit` to a number from 1 to 1000.

### Export transaction history as CSV

On **Transactions**, apply any filters and select **Export CSV**. The browser downloads `transactions.csv` with every matching entry, newest first, including entries on other pages. Clear the filters to export the entire history.

From the CLI, use `mediaman transactions --csv --output history.csv` to save the export locally. A successful download replaces an existing file at that path. Omit `--output` to write CSV to standard output. The same administrator key and filters apply. CSV includes all matching entries unless you specify `--limit`.

The UTF-8 file includes one row per transaction. The `details` column contains JSON for action-specific values such as previous and updated descriptions. MediaMan prefixes text that could trigger a spreadsheet formula with an apostrophe.

### List users and permissions

The four `list-*` commands print tables by default. For scripts, add `--json` to get the original JSON output, for example `mediaman list-files library --json`.

Use `--keyring` to query a remote server with the [saved token](#save-a-token-in-gnome-keyring) for that address. Set the server and certificate once for the current shell, or pass `--url` and `--ca-file` on each command.

```bash
export MEDIAMAN_URL=https://192.168.1.50
export MEDIAMAN_CA_FILE="$PWD/mediaman-root.crt"
mediaman list-containers --keyring
mediaman list-files --keyring
mediaman list-files library --keyring
mediaman list-users --keyring
mediaman list-profiles --keyring
```

The remote container list shows readable containers with your effective `upload` and `manage` rights. The file list includes only files you can read. With a user token, `list-users` shows your account and `list-profiles` shows your memberships. The full directory requires administrator access. Both directory commands require a server with the `/v1/directory` endpoint.

Without `--keyring`, these operator commands use the local database and report the entire catalog. In the exercise, both `library` and `drafts` appear. The `active` flag means the user has a current token. The `disabled` flag means the account is suspended, even if it has a current token. The `creator` flag means at least one file credits that user.

| Command | Output |
| --- | --- |
| `mediaman list-users` | Usernames, profile memberships, account status, token status and creator status |
| `mediaman list-profiles` | Profiles and their members |
| `mediaman list-containers` | Container visibility, granted profiles, members and rights |
| `mediaman list-files` | All file metadata, including container and creator |
| `mediaman list-files library` | File metadata for `library` |
| `mediaman permissions library` | Grants for `library`, including legacy application clients |

### PostgreSQL

MediaMan defaults to PostgreSQL. Create a database owned by the account that runs MediaMan. For a local server using your current PostgreSQL role, run `createdb mediaman` once. The first MediaMan command creates the tables. The default connection URL is `postgresql:///mediaman`.

For a different database, set `MEDIAMAN_DATABASE_URL` in both environments. For example, `export MEDIAMAN_DATABASE_URL=postgresql://media@localhost/library` connects as `media` to `library`. The role needs permission to create tables in its schema.

### SQLite

Set `MEDIAMAN_BACKEND=sqlite` for the session or put `--backend sqlite` before each subcommand. The default file is `~/.local/share/mediaman/catalog.sqlite3`. Set `MEDIAMAN_DATA_DIR` or pass `--data-dir PATH` to change the directory. Explicit options take precedence.

For example, run `mediaman --backend sqlite --data-dir /srv/mediaman serve` for a local catalog. To change the port, add `--port 8080` after `serve` and update the client address.

### Import and share files

Names for users, profiles and containers are case-sensitive. Use 1–64 ASCII letters, digits, hyphens or underscores, starting with a letter or digit. Use `mediaman create NAME` for a private container or `mediaman create NAME --public` for public files. Choose visibility at creation time.

Each `mediaman add CONTAINER FILE --creator USER` copies the file and prints a new ID. Add `--description "Sunset over the harbor"` to save a description with the file. Keep the ID for permission changes. Importing the same filename again creates a separate resource with its own grants. The server uses the filename extension to infer the media type.

### Backup and restore

For PostgreSQL, use `pg_dump` to back up the database and `pg_restore` for a custom-format backup. For SQLite, stop the server and pause administrative commands before copying `catalog.sqlite3` and `pending-audit.sqlite3` if present. The second file holds access records waiting for a catalog write. For a catalog from before database media storage, include the original `files/` directory too. Restore to a separate database or directory and point the server at it. A backup includes the media, token digests and permissions at the time of the backup.

### Migrate to PostgreSQL

Pause writes to the SQLite catalog and back it up. Create an empty PostgreSQL database and set `MEDIAMAN_DATABASE_URL` if needed. For an older catalog, keep `files/` next to `catalog.sqlite3` during migration. Use the directory containing that SQLite database.

```bash
# Copy the existing SQLite catalog into the configured PostgreSQL database.
mediaman --backend postgresql --data-dir ~/.local/share/mediaman migrate-sqlite
```

The command reads the SQLite source without modifying it. It copies the media, IDs, users, token digests, permissions and transaction history in one PostgreSQL transaction. If a file is missing or its size differs from the catalog, the copy rolls back. Correct the source and retry. A populated destination is rejected.

After migration, select PostgreSQL for the CLI and server. Check a listing and download a file with an existing token before retiring the old catalog.

### Older catalogs

Existing media automatically gains a separate storage ID and a reference from each resource. Assign profiles to containers to restore private access and uploads. Older resource grants and container-wide upload switches are retained as historical records. They confer no access under the container profile model.


Opening an older catalog with SQLite imports its `files/<id>` contents into the database in one transaction. The original files remain on disk. Keep them until you have verified the upgrade and backed up the updated database. If the upgrade fails, restore the missing or damaged file and retry.

Files imported before creator tracking show a null creator. Existing application tokens still work for those files in their original container. To move a reader to a user token, register the user, assign a profile and grant that profile access to the container. Check access before retiring the old token with `mediaman revoke CONTAINER CLIENT`. The container permission report lists these clients under `legacy_clients`.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Connection refused | Start the server and check the host and port. The development server listens on `127.0.0.1` only. |
| HTTP 401 | Check the bearer header and whether the token was replaced or revoked. |
| HTTP 404 | Check the container and ID. A private file hidden from this user also returns 404. |
| Empty resource list | Check the selected backend and database, then use `mediaman permissions CONTAINER` to verify the profile and its members. |
| Access continues after removing a grant | Check other profiles and public visibility. Test with a fresh request. |
| HTTP 416 | Check the file size and request a range that starts before the end of the file. |
| Foreign key error on a CLI command | Confirm that the named user, profile, container or resource already exists in this catalog. |
| Unique constraint error | The name, membership or grant already exists. Check the target before repeating the command. |
