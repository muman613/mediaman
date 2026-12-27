"""Keep MediaMan access tokens in a dedicated GNOME Keyring collection."""

from contextlib import closing, contextmanager

import click

from .client import server_origin

_COLLECTION = "MediaMan Access Tokens"


@contextmanager
def _keyring(*, create=False):
    """Use the native password prompt and relock only MediaMan's collection."""
    try:
        import secretstorage
        from jeepney.wrappers import DBusErrorResponse
        from secretstorage.exceptions import PromptDismissedException, SecretStorageException
    except ImportError:
        raise click.ClickException("Install MediaMan with the keyring extra to use GNOME Keyring.") from None

    try:
        with closing(secretstorage.dbus_init()) as connection:
            matches = [item for item in secretstorage.get_all_collections(connection)
                       if item.get_label() == _COLLECTION]
            if len(matches) > 1:
                raise click.ClickException(f"Multiple {_COLLECTION} keyrings found. Rename the duplicate.")
            if matches:
                collection = matches[0]
            elif create:
                collection = secretstorage.create_collection(connection, _COLLECTION)
            else:
                raise click.ClickException("No MediaMan keyring yet. Enter a token and select Save in GNOME Keyring.")
            if collection.is_locked() and (collection.unlock(timeout=120) or collection.is_locked()):
                raise click.ClickException("Keyring unlock canceled or still locked.")
            try:
                yield collection
            finally:
                collection.lock()
                if not collection.is_locked():
                    raise click.ClickException("Could not lock the MediaMan keyring. Check it in Passwords and Keys.")
    except PromptDismissedException:
        raise click.ClickException("Keyring setup or unlock canceled.") from None
    except TimeoutError:
        raise click.ClickException("The keyring prompt timed out. Try again.") from None
    except (SecretStorageException, DBusErrorResponse, OSError):
        raise click.ClickException("Cannot access GNOME Keyring. Check the desktop Secret Service.") from None


def _attributes(url):
    return {"application": "mediaman", "credential": "access-token",
            "server": server_origin(url, require_tls=True)}


def _find(collection, attributes):
    items = list(collection.search_items(attributes))
    if len(items) > 1:
        raise click.ClickException("Duplicate tokens for this server. Check Passwords and Keys.")
    return items[0] if items else None


def store_token(url, token):
    """Store a verified token for one server, replacing only its previous token."""
    attributes = _attributes(url)
    if not token.strip():
        raise click.ClickException("Enter an access token first.")
    with _keyring(create=True) as collection:
        _find(collection, attributes)
        collection.create_item(f"MediaMan token for {attributes['server']}", attributes,
                               token.strip().encode("utf-8"), replace=True)


def read_token(url):
    """Unlock and retrieve the selected server's token without displaying it."""
    attributes = _attributes(url)
    with _keyring() as collection:
        item = _find(collection, attributes)
        if item is None:
            raise click.ClickException("No saved token for this server. Enter a token to connect.")
        try:
            token = item.get_secret().decode("utf-8").strip()
        except UnicodeError:
            raise click.ClickException("The stored token is invalid. Enter a replacement.") from None
        if not token:
            raise click.ClickException("The stored token is empty. Enter a replacement.")
        return token


def forget_token(url):
    """Remove this server's saved token and leave all other entries intact."""
    attributes = _attributes(url)
    with _keyring() as collection:
        item = _find(collection, attributes)
        if item is not None:
            item.delete()
