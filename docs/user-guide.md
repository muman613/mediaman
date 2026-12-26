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

## Use the web interface

Start the server with `mediaman --backend sqlite serve` for SQLite or `mediaman serve` for PostgreSQL. Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/). For a different port, update the address to match `--port`. The administrator key appears in the terminal at startup unless the operator configured `MEDIAMAN_ADMIN_TOKEN`. A generated key lasts until the server stops. Keep this key private because it gives access to every file and account.

### Share a container with a profile

1. Sign in with the administrator key. In **Containers**, choose **Create container** and leave visibility set to **Private**.
2. In **Users**, add a creator and a reader. In **Profiles**, create a profile such as `reviewers`.
3. Back in **Users**, select **Manage** beside the reader, choose the profile and select **Assign profile**. Open **Manage** again, select **Issue token** and copy it for the reader. A replacement invalidates the old token.
4. In **Library**, select **Upload resource**, choose a file, container and creator, then upload. You can describe the image or file in **Description**. The resource page shows the description. For images, the description also serves as alternative text.
5. In **Containers**, open **Permissions** beside the container. Choose the profile and select **Grant access**. Every member can now read all resources in that container.

Check **Upload** to let members add resources, including to an empty container. Check **Edit & delete** to let them change descriptions, delete resources and transfer them to another container. Select **Save** to change an existing grant or **Remove** to withdraw it. A user's rights combine all their profiles. Public containers allow anyone to read.

### Move or copy a resource

Open a resource and choose **Move or copy**. The list shows other containers where your profiles allow uploads. You need **Edit & delete** in the source container and **Upload** in the destination. Administrators can use any container.

**Move** keeps the ID and changes the container. **Copy** creates a new ID with the same creator, filename and description. Each description can then be edited independently. Both entries share the same media bytes. Deleting an entry removes its media only when it was the last reference. The destination's permissions apply to the transferred resource.

The administrator can also run `mediaman move RESOURCE_ID CONTAINER` or `mediaman copy RESOURCE_ID CONTAINER`. Both commands print the resulting ID.

### Browse and preview resources

Sign in with your user token. The library shows public files and resources in containers assigned to your profiles. Search by filename, filter by container or type, or switch between grid and list views. Select a file to preview it or download it. Preview support depends on the browser and format. Use the sign-out button beside your name when finished.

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

## Read a file

For the exercise, use the token already in the shell. For a separate session, set `token` to the value supplied by your operator and choose an output path with `output=./downloaded-file`. Replace the host and container in `base` with the values you received. Use an HTTPS address for remote connections.

```bash
# List the files available to this user.
base=http://127.0.0.1:8000/v1/containers/library/resources
curl -fsS -H "Authorization: Bearer $token" "$base"
```

The response contains a `resources` array. Each entry has an `id`, original `filename`, `media_type`, byte `size`, `creator` and `description`. Bob sees only `README.md`. In a separate session, set `shared` to the ID from this list. The exercise already stored it in `shared`.

```bash
# Save the document under a new name and preview its first 32 bytes.
curl -fsS -H "Authorization: Bearer $token" "$base/$shared" -o "${output:-$MEDIAMAN_DATA_DIR/copy.md}"
curl -fsS -H "Authorization: Bearer $token" -H 'Range: bytes=0-31' "$base/$shared"
```

For a public container, omit the authorization header.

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

Use the same database settings for the CLI and the server. MediaMan stores the imported bytes, resource metadata, users and permissions together.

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

For PostgreSQL, use `pg_dump` to back up the database and `pg_restore` for a custom-format backup. For SQLite, stop the server and pause administrative commands before copying `catalog.sqlite3`. For a catalog from before database media storage, include the original `files/` directory too. Restore to a separate database or directory and point the server at it. A backup includes the media, token digests and permissions at the time of the backup.

### Migrate to PostgreSQL

Pause writes to the SQLite catalog and back it up. Create an empty PostgreSQL database and set `MEDIAMAN_DATABASE_URL` if needed. For an older catalog, keep `files/` next to `catalog.sqlite3` during migration. Use the directory containing that SQLite database.

```bash
# Copy the existing SQLite catalog into the configured PostgreSQL database.
mediaman --backend postgresql --data-dir ~/.local/share/mediaman migrate-sqlite
```

The command reads the SQLite source without modifying it. It copies the media, IDs, users, token digests and permissions in one PostgreSQL transaction. If a file is missing or its size differs from the catalog, the copy rolls back. Correct the source and retry. A populated destination is rejected.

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
