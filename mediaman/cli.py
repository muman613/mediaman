"""Browse MediaMan over HTTP, administer a local catalog and start the server."""

import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
from configparser import ConfigParser, Error as ConfigError
from functools import partial
from pathlib import Path
from unicodedata import combining, east_asian_width
from urllib.parse import urlencode

import click
import psycopg2

from .api import create_app
from .audit import LOCAL
from . import credentials
from .client import (
    download_resource, localize_file_times, read_catalog, save_response, server_origin, server_response,
    upload_resource,
)
from .metadata import MEDIA_TYPES, properties_label
from .store import Store


def _name(ctx, param, value):
    if value is None:
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise click.BadParameter(
            "Use 1–64 letters, digits, hyphens or underscores, starting with a letter or digit."
        )
    return value


def _client_defaults():
    """Read connection settings from this directory without executing the file."""
    path = Path(".mediaman.conf")
    parser = ConfigParser(interpolation=None)
    try:
        parser.read_string("[DEFAULT]\n" + path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ConfigError) as error:
        raise click.ClickException(f"Cannot read {path}. Check the file and its key=value settings.") from error

    settings = parser["mediaman"] if "mediaman" in parser else parser.defaults()
    defaults = {}
    for key in ("url", "ca_file"):
        value = settings.get(key) or settings.get(f"mediaman_{key}")
        if value:
            if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
                value = value[1:-1]
            if value:
                defaults[key] = os.path.expanduser(value) if key == "ca_file" else value
    return defaults


@click.group()
@click.option(
    "--backend",
    envvar="MEDIAMAN_BACKEND",
    type=click.Choice(["postgresql", "sqlite"]),
    default="postgresql",
    show_default=True,
)
@click.option(
    "--data-dir",
    envvar="MEDIAMAN_DATA_DIR",
    type=click.Path(file_okay=False, path_type=Path),
    default="~/.local/share/mediaman",
    show_default=True,
)
@click.pass_context
def _commands(ctx, data_dir: Path, backend: str):
    """Manage users, profiles, media containers and resource access."""
    command = ctx.invoked_subcommand
    if command in {"list-users", "list-profiles", "list-containers", "list-files"}:
        # Wait for --keyring before opening or initializing a local database.
        ctx.obj = partial(Store, data_dir, backend)
    elif command in {"browser", "catalog", "transactions", "download", "upload"}:
        # Click gives command-line options and environment variables priority over default_map.
        ctx.default_map = {command: _client_defaults()}
    else:
        ctx.obj = Store(data_dir, backend)


_server_url = click.option(
    "--url", envvar="MEDIAMAN_URL", default="http://127.0.0.1:8000", show_default=True,
    help="MediaMan server origin (or set MEDIAMAN_URL or url in .mediaman.conf).",
)
_ca_file = click.option("--ca-file", type=click.Path(exists=True, dir_okay=False, path_type=Path),
                        envvar="MEDIAMAN_CA_FILE",
                        help="Trusted CA certificate (or set MEDIAMAN_CA_FILE or ca_file in .mediaman.conf).")


def _remote_listing(ctx, param, enabled):
    """Load client settings before URL and CA validation only for remote listings."""
    if enabled and not ctx.resilient_parsing:
        ctx.default_map = _client_defaults()
    return enabled


def _check_credential_destination(url):
    """Require explicit connection settings before using an unscoped credential."""
    origin = server_origin(url, require_tls=True)
    ctx = click.get_current_context()
    source = click.core.ParameterSource.DEFAULT_MAP
    if ctx.get_parameter_source("url") == source:
        raise click.UsageError("For credentials, specify the server with --url or MEDIAMAN_URL "
                               "instead of relying on .mediaman.conf.")
    if origin.startswith("https://") and ctx.get_parameter_source("ca_file") == source:
        raise click.UsageError("For credentials, specify the trusted certificate with --ca-file "
                               "or MEDIAMAN_CA_FILE instead of relying on .mediaman.conf.")


def _list_options(command):
    """Select the listing source and output format."""
    command = click.option("--json", "as_json", is_flag=True, help="Print the original JSON output.")(command)
    command = click.option(
        "--keyring", is_flag=True, is_eager=True, callback=_remote_listing,
        help="Query the server using its saved GNOME Keyring token."
    )(command)
    return _server_url(_ca_file(click.pass_obj(command)))


def _cell(value):
    """Keep each value on one line, including descriptions supplied by other users."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if value is None or value == "":
        return "-"
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in str(value))


def _width(text):
    """Count terminal columns for ordinary, wide and combining characters."""
    return sum(2 if east_asian_width(char) in ("W", "F") else 1
               for char in text if not combining(char))


def _table(headers, rows):
    """Align columns without truncating paths, IDs or other metadata."""
    lines = [headers]
    lines.extend(tuple(_cell(value) for value in row) for row in rows)
    widths = [max(map(_width, column)) for column in zip(*lines)]
    for index, row in enumerate(lines):
        cells = [value + " " * (width - _width(value)) for value, width in zip(row, widths)]
        click.echo("  ".join(cells).rstrip())
        if index == 0:
            click.echo("  ".join("-" * width for width in widths))


@_commands.command()
@_server_url
@_ca_file
@click.option("--keyring", is_flag=True, help="Use the server's saved GNOME Keyring token instead of MEDIAMAN_TOKEN.")
def catalog(url: str, ca_file: Path | None, keyring: bool):
    """List readable containers and files using MEDIAMAN_TOKEN if set."""
    token = credentials.read_token(url) if keyring else os.getenv("MEDIAMAN_TOKEN")
    if token and not keyring:
        _check_credential_destination(url)
    result = read_catalog(url, token, ca_file=ca_file, require_tls=keyring)
    click.echo(json.dumps(result, indent=2))


@_commands.command()
@_server_url
@_ca_file
@click.option("--pick", type=click.Choice(["input", "output"]), help="Return a JSON selection on stdout.")
@click.option("--kind", type=click.Choice(list(MEDIA_TYPES)), help="Filter input files by media type.")
@click.option("--extension", multiple=True, help="Allowed input suffix, such as .png. Repeat as needed.")
@click.option("--limit", type=click.IntRange(min=1), default=1, help="Maximum number of input files.")
@click.option("--filename", default="", help="Suggested output filename.")
@click.option("--location", default="", help="Initial container and folder.")
def browser(url, ca_file, pick, kind, extension, limit, filename, location):
    """Explore the library or select files and destinations for another application."""
    if pick:
        try:
            from .picker import choose
        except ImportError as error:
            raise click.ClickException("Install MediaMan with the picker extra to use PySide6.") from error
        result = choose(url, ca_file, pick, kind, extension, limit, filename, location)
        if result is not None:
            click.echo(json.dumps(result))
        return
    try:
        from .browser import launch
    except ImportError as error:
        raise click.ClickException("Install MediaMan with the picker extra to use PySide6.") from error
    token = os.getenv("MEDIAMAN_TOKEN", "")
    if token:
        _check_credential_destination(url)
    launch(url, ca_file, token)


def _progress(done, total):
    """Keep machine-readable transfer progress separate from the JSON result."""
    click.echo(f"progress {done} {total or 0}", err=True)


@_commands.command()
@_server_url
@_ca_file
@click.option("--progress", is_flag=True, help="Report transferred bytes and total on stderr.")
@click.argument("resource_id")
@click.argument("output", type=click.Path(dir_okay=False, path_type=Path))
def download(url, ca_file, progress, resource_id, output):
    """Download a resource by ID using the saved MediaMan token."""
    download_resource(url, credentials.read_token(url), resource_id, output, ca_file=ca_file,
                      progress=_progress if progress else None)


@_commands.command()
@_server_url
@_ca_file
@click.option("--folder", default="")
@click.option("--filename")
@click.option("--progress", is_flag=True, help="Report transferred bytes and total on stderr.")
@click.argument("container", callback=_name)
@click.argument("source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def upload(url, ca_file, folder, filename, progress, container, source):
    """Upload a file with the saved MediaMan token and print its JSON receipt."""
    receipt = upload_resource(url, credentials.read_token(url), container, source,
                              folder=folder, filename=filename, ca_file=ca_file,
                              progress=_progress if progress else None)
    click.echo(json.dumps(receipt))


def _list_directory(open_store, section, keyring, url, ca_file):
    """Read account or membership records from the selected source."""
    if keyring:
        with server_response(url, "/v1/directory", credentials.read_token(url),
                             ca_file=ca_file, require_tls=True) as response:
            entries = json.load(response)[section]
    else:
        store = open_store()
        entries = store.directory()[section]
        store.record_access(LOCAL, f"list_{section}", count=len(entries))
    return entries


@_commands.command()
@_list_options
def list_users(open_store, keyring, url, ca_file, as_json):
    """List local users or the account visible to the saved token."""
    users = _list_directory(open_store, "users", keyring, url, ca_file)
    if as_json:
        return click.echo(json.dumps(users, indent=2))
    _table(("User", "Active token", "Disabled", "Creator", "Profiles"), (
        (name, user["active"], user["disabled"], user["creator"], ", ".join(user["profiles"]))
        for name, user in users.items()
    ))


@_commands.command()
@_list_options
def list_profiles(open_store, keyring, url, ca_file, as_json):
    """List local profiles or the memberships visible to the saved token."""
    profiles = _list_directory(open_store, "profiles", keyring, url, ca_file)
    if as_json:
        return click.echo(json.dumps(profiles, indent=2))
    _table(("Profile", "Members"), ((name, ", ".join(members)) for name, members in profiles.items()))


@_commands.command()
@_list_options
def list_containers(open_store, keyring, url, ca_file, as_json):
    """List local container grants or readable containers and effective rights."""
    if keyring:
        catalog = read_catalog(url, credentials.read_token(url), ca_file=ca_file, require_tls=True)
        containers = {
            name: {key: info[key] for key in ("public", "upload", "manage")}
            for name, info in catalog["containers"].items()
        }
    else:
        store = open_store()
        directory = store.directory()
        containers = {
            name: {"public": public, "profiles": directory["grants"][name]}
            for name, public in directory["containers"].items()
        }
        store.record_access(LOCAL, "list_containers", count=len(containers))
    if as_json:
        return click.echo(json.dumps(containers, indent=2))
    if keyring:
        _table(("Container", "Public", "Upload", "Manage"), (
            (name, info["public"], info["upload"], info["manage"])
            for name, info in containers.items()
        ))
        return
    rows = []
    for name, info in containers.items():
        if not info["profiles"]:
            rows.append((name, info["public"], None, None, None, None))
        for profile, grant in info["profiles"].items():
            rows.append((name, info["public"], profile, ", ".join(grant["members"]),
                         grant["upload"], grant["manage"]))
    _table(("Container", "Public", "Profile", "Members", "Upload", "Manage"), rows)


@_commands.command()
@click.argument("container", required=False, callback=_name)
@_list_options
def list_files(open_store, container, keyring, url, ca_file, as_json):
    """List file metadata in all accessible containers or just CONTAINER."""
    if keyring:
        catalog = read_catalog(url, credentials.read_token(url), ca_file=ca_file, require_tls=True)
        containers = catalog["containers"]
        if container and container not in containers:
            raise click.ClickException("Unknown or inaccessible container.")
        files = [
            dict(resource, container=name)
            for name, info in containers.items() if not container or name == container
            for resource in info["resources"]
        ]
    else:
        files = open_store().list_files(container)
        localize_file_times(files)
    if as_json:
        return click.echo(json.dumps(files, indent=2))
    _table(("Path", "Bytes", "Creator", "Modified", "Media type", "ID", "Description", "Properties"), (
        (item["path"], item["size"], item["creator"], item["last_modified"], item["media_type"],
         item["id"], item["description"], properties_label(item))
        for item in files
    ))


@_commands.command()
@click.pass_obj
def index_metadata(store: Store):
    """Inspect existing files that lack FFmpeg metadata."""
    if not shutil.which("ffprobe"):
        raise click.ClickException("Install FFmpeg and make ffprobe available on PATH.")
    click.echo(f"Indexed {store.index_metadata()} media objects.")


@_commands.command()
@click.argument("container", callback=_name)
@click.option("--public", is_flag=True, help="Allow anonymous reads.")
@click.pass_obj
def create(store: Store, container: str, public: bool):
    """Create a private container unless --public is specified."""
    store.create(container, public)


@_commands.command()
@click.argument("container", callback=_name)
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--folder", default="", help="Folder within the container, e.g. trips/2026.")
@click.option(
    "--creator", required=True, callback=_name, help="Registered user responsible for the import."
)
@click.option("--description", default="", help="Plain-text description of the resource.")
@click.pass_obj
def add(store: Store, container: str, file: Path, creator: str, description: str, folder: str):
    """Import a file into a container and print its resource ID."""
    click.echo(store.add(container, file, creator, description=description, folder=folder))


@_commands.command()
@click.argument("resource_id")
@click.argument("filename")
@click.pass_obj
def rename(store: Store, resource_id: str, filename: str):
    """Change the filename of one resource."""
    store.rename_resource(resource_id, filename)


@_commands.command()
@_server_url
@_ca_file
@click.option("--actor", default="", help="Filter by exact actor name.")
@click.option("--resource-id", default="", help="Include copies made from or to this ID.")
@click.option("--before", default="", help="Show entries older than this transaction ID.")
@click.option("--limit", type=click.IntRange(1, 1000), help="Maximum entries (JSON defaults to 50).")
@click.option("--csv", "as_csv", is_flag=True, help="Export all matching entries as CSV to stdout.")
@click.option(
    "-o", "--output", type=click.Path(dir_okay=False, path_type=Path),
    help="Save the CSV export to this file.",
)
def transactions(
    url: str, ca_file: Path | None, actor: str, resource_id: str, before: str, limit: int | None,
    as_csv: bool, output: Path | None,
):
    """Read administrator-only history using MEDIAMAN_ADMIN_TOKEN or a hidden prompt."""
    _check_credential_destination(url)
    key = os.getenv("MEDIAMAN_ADMIN_TOKEN") or click.prompt(
        "Administrator key", hide_input=True, err=True
    )
    filters = {"actor": actor, "resource_id": resource_id, "before": before}
    if limit is not None:
        filters["limit"] = limit
    if as_csv or output:
        filters["format"] = "csv"
    path = "/v1/transactions?" + urlencode(filters)
    with server_response(url, path, key, administrator=True, ca_file=ca_file) as response:
        if not (as_csv or output):
            click.echo(json.dumps(json.load(response), indent=2))
            return
        if response.headers.get_content_type() != "text/csv":
            raise click.ClickException("The server did not return a CSV export.")
        if output:
            save_response(response, output, "CSV download")
        else:
            shutil.copyfileobj(response, sys.stdout.buffer)


@_commands.command()
@click.argument("resource_id")
@click.argument("container", callback=_name)
@click.option("--folder", default="", help="Destination folder within the container.")
@click.pass_obj
def move(store: Store, resource_id: str, container: str, folder: str):
    """Move a resource to another container or folder, keeping its ID."""
    click.echo(store.transfer_resource(resource_id, container, copy=False, folder=folder))


@_commands.command()
@click.argument("resource_id")
@click.argument("container", callback=_name)
@click.option("--folder", default="", help="Destination folder within the container.")
@click.pass_obj
def copy(store: Store, resource_id: str, container: str, folder: str):
    """Create a resource sharing the same media and print the new ID."""
    click.echo(store.transfer_resource(resource_id, container, copy=True, folder=folder))


@_commands.command()
@click.argument("username", callback=_name)
@click.pass_obj
def user_add(store: Store, username: str):
    """Register a user."""
    store.create_user(username)


@_commands.command()
@click.argument("username", callback=_name)
@click.pass_obj
def token(store: Store, username: str):
    """Print a new user token and invalidate the previous one."""
    click.echo(store.issue_token(username))


@_commands.command()
@click.argument("username", callback=_name)
@click.pass_obj
def revoke_token(store: Store, username: str):
    """Invalidate a user's token."""
    store.revoke_token(username)


@_commands.command()
@click.argument("profile", callback=_name)
@click.pass_obj
def profile_add(store: Store, profile: str):
    """Create a profile with no initial read permissions."""
    store.create_profile(profile)


@_commands.command()
@click.argument("username", callback=_name)
@click.argument("profile", callback=_name)
@click.pass_obj
def assign(store: Store, username: str, profile: str):
    """Assign a profile to a user."""
    store.assign(username, profile)


@_commands.command()
@click.argument("username", callback=_name)
@click.argument("profile", callback=_name)
@click.pass_obj
def unassign(store: Store, username: str, profile: str):
    """Remove a user's membership in a profile."""
    store.unassign(username, profile)


@_commands.command()
@click.argument("container", callback=_name)
@click.argument("profile", callback=_name)
@click.option("--upload", is_flag=True, help="Allow uploads and incoming moves and copies.")
@click.option("--manage", is_flag=True, help="Allow editing, deleting and transferring resources.")
@click.pass_obj
def allow(store: Store, container: str, profile: str, upload: bool, manage: bool):
    """Set a profile's access to a container. Defaults to read only."""
    store.allow(container, profile, upload=upload, manage=manage)


@_commands.command()
@click.argument("container", callback=_name)
@click.argument("profile", callback=_name)
@click.pass_obj
def deny(store: Store, container: str, profile: str):
    """Withdraw a profile's access to a container."""
    store.deny(container, profile)


@_commands.command()
@click.argument("container", callback=_name)
@click.pass_obj
def permissions(store: Store, container: str):
    """Show container visibility, granted profiles and their members."""
    click.echo(json.dumps(store.permissions(container), indent=2))


@_commands.command()
@click.argument("container", callback=_name)
@click.argument("client", callback=_name)
@click.pass_obj
def revoke(store: Store, container: str, client: str):
    """Revoke a legacy application token for one container."""
    store.revoke(container, client)


@_commands.command()
@click.pass_obj
def migrate_sqlite(store: Store):
    """Copy the SQLite catalog in --data-dir into an empty PostgreSQL catalog."""
    store.migrate_sqlite()


@_commands.command()
@click.option("--port", type=click.IntRange(1, 65535), default=8000, show_default=True)
@click.pass_obj
def serve(store: Store, port: int):
    """Start a development server on the local loopback interface."""
    admin_key = os.getenv("MEDIAMAN_ADMIN_TOKEN")
    if not admin_key:
        admin_key = secrets.token_urlsafe(32)
        click.echo(f"Web administrator key: {admin_key}", err=True)
    app = create_app(store, admin_key=admin_key)
    app.config["SESSION_COOKIE_SECURE"] = False
    app.run(host="127.0.0.1", port=port, debug=False)


def main():
    """Run the command line interface and report storage errors concisely."""
    try:
        _commands()
    except (OSError, sqlite3.Error, psycopg2.Error, ValueError) as error:
        raise SystemExit(f"Error: {error}") from error
