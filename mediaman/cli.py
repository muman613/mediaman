"""Administer MediaMan locally and start its development server."""

import json
import os
import re
import secrets
import sqlite3
from pathlib import Path

import click
import psycopg2

from .api import create_app
from .store import Store


def _name(ctx, param, value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        raise click.BadParameter(
            "Use 1–64 letters, digits, hyphens or underscores, starting with a letter or digit."
        )
    return value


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
    ctx.obj = Store(data_dir, backend)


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
@click.option(
    "--creator", required=True, callback=_name, help="Registered user responsible for the import."
)
@click.option("--description", default="", help="Plain-text description of the resource.")
@click.pass_obj
def add(store: Store, container: str, file: Path, creator: str, description: str):
    """Import a file into a container and print its resource ID."""
    click.echo(store.add(container, file, creator, description=description))


@_commands.command()
@click.argument("resource_id")
@click.argument("container", callback=_name)
@click.pass_obj
def move(store: Store, resource_id: str, container: str):
    """Move a resource to another container, keeping its ID and grants."""
    click.echo(store.transfer_resource(resource_id, container, copy=False))


@_commands.command()
@click.argument("resource_id")
@click.argument("container", callback=_name)
@click.pass_obj
def copy(store: Store, resource_id: str, container: str):
    """Create a resource sharing the same media and print the new ID."""
    click.echo(store.transfer_resource(resource_id, container, copy=True))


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
