"""Exercise GNOME Keyring behavior without using the desktop's real credentials."""

from unittest.mock import Mock

import click
import pytest

from mediaman import credentials


@pytest.fixture
def collection(monkeypatch):
    """Provide a dedicated collection with a simulated native unlock prompt."""
    storage = pytest.importorskip("secretstorage")
    ring = Mock()
    ring.get_label.return_value = "MediaMan Access Tokens"
    ring.is_locked.return_value = True
    ring.unlock.return_value = False
    ring.unlock.side_effect = lambda timeout: setattr(ring.is_locked, "return_value", False)
    ring.lock.side_effect = lambda: setattr(ring.is_locked, "return_value", True)
    ring.search_items.return_value = []
    monkeypatch.setattr(storage, "dbus_init", Mock())
    monkeypatch.setattr(storage, "get_all_collections", lambda connection: [ring])
    return ring


def test_server_scoped_tokens(collection):
    """Use a canonical server origin and relock after every operation."""
    credentials.store_token("https://MEDIA.example:443/", "sample")
    _, attributes, value = collection.create_item.call_args.args
    assert attributes["server"] == "https://media.example"
    assert value == b"sample" and collection.is_locked()
    item = Mock()
    item.get_secret.return_value = value
    collection.search_items.side_effect = lambda attrs: [item] if attrs == attributes else []
    with pytest.raises(click.ClickException, match="No saved token"):
        credentials.read_token("https://media.example:8443")
    assert credentials.read_token("https://media.example") == "sample"
    assert collection.is_locked()
    credentials.forget_token("https://media.example/")
    item.delete.assert_called_once()
    assert collection.is_locked()


def test_cancel_unlock(collection):
    """A dismissed prompt must leave the credential unread."""
    collection.unlock.side_effect = None
    collection.unlock.return_value = True
    with pytest.raises(click.ClickException, match="canceled"):
        credentials.read_token("https://media.example")
    collection.search_items.assert_not_called()
    assert collection.is_locked()
