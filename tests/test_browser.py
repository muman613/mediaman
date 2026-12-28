"""Exercise the optional PySide6 browser against a local MediaMan server."""

from io import BytesIO
from pathlib import Path
from threading import Thread
from time import monotonic

import pytest
from werkzeug.serving import make_server

from mediaman.api import create_app
from mediaman.store import Store

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from mediaman.browser import Browser


def _until(condition):
    """Allow the Qt event loop to deliver asynchronous results."""
    deadline = monotonic() + 5
    while not condition():
        assert monotonic() < deadline
        QTest.qWait(20)


def test_desktop_library(tmp_path, monkeypatch):
    """Check folder counts, thumbnail loading, local copies and permission-sensitive actions."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.delenv("MEDIAMAN_MQTT_HOST", raising=False)
    app = QApplication.instance() or QApplication([])
    store = Store(tmp_path, "sqlite")
    store.create("library")
    store.create_user("alice")
    store.create_profile("editors")
    store.assign("alice", "editors")
    store.allow("library", "editors")
    token = store.issue_token("alice")
    image = QPixmap(80, 40)
    image.fill(Qt.red)
    source = tmp_path / "frame.jpg"
    assert image.save(str(source))
    data = source.read_bytes()
    resource = store.import_media("library", source.name, BytesIO(data), "alice",
                                  folder="photos", description="<b>Photo</b>")
    store.cache_video_poster(resource, data)
    store.import_media("library", "notes.txt", BytesIO(b"notes"), "alice", folder="photos/archive")
    server = make_server("127.0.0.1", 0, create_app(store), threaded=True)
    thread = Thread(target=server.serve_forever)
    thread.start()
    window = Browser(f"http://127.0.0.1:{server.server_port}", None, token)
    settings = tmp_path / "settings.ini"
    window.settings = QSettings(str(settings), QSettings.IniFormat)
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(Path(url.toLocalFile())) or True)
    try:
        window.show()
        window._connect()
        _until(lambda: window.tiles.count() == 1)
        window.poll.stop()
        window._open(window.tiles.item(0))
        assert "1 folder · 1 file" in window.tiles.item(0).toolTip()
        window._open(window.tiles.item(0))
        tile = window.tiles.item(1)
        assert "&lt;b&gt;Photo&lt;/b&gt;" in tile.toolTip()
        _until(lambda: tile.icon().actualSize(window.tiles.iconSize()).width() == 160)
        position = window.tiles.visualItemRect(tile).center()
        QTest.mouseClick(window.tiles.viewport(), Qt.LeftButton, pos=position)
        QTest.mouseDClick(window.tiles.viewport(), Qt.LeftButton, pos=position)
        _until(lambda: bool(opened))
        copy = opened[0]
        assert copy.parent.parent == Path("/tmp") and copy.name == source.name
        assert copy.stat().st_mode & 0o777 == 0o400
        assert copy.read_bytes() == data

        choices = []
        destinations = []
        target = tmp_path / "saved.jpg"

        def choose():
            menu = app.activePopupWidget()
            choices.append([action.text() for action in menu.actions()])
            menu.setActiveAction(menu.actions()[-1])
            QTest.keyClick(menu, Qt.Key_Return)

        def confirm():
            app.activeModalWidget().button(QMessageBox.Yes).click()

        def save(parent, title, path):
            destinations.append(Path(path))
            return (str(target) if len(destinations) == 1 else "", "")

        monkeypatch.setattr(QFileDialog, "getSaveFileName", save)
        QTimer.singleShot(0, choose)
        window._menu(position)
        _until(lambda: window.transfer is None)
        assert choices[-1] == ["Download…"]
        assert target.read_bytes() == data
        window.settings = QSettings(str(settings), QSettings.IniFormat)
        QTimer.singleShot(0, choose)
        window._menu(position)
        assert destinations[-1] == tmp_path / source.name

        store.allow("library", "editors", manage=True)
        window._watch_library()
        _until(lambda: window.containers["library"]["manage"])
        assert window.heading.text() == "library/photos"
        QTimer.singleShot(0, choose)
        QTimer.singleShot(100, confirm)
        window._menu(position)
        assert choices[-1] == ["Download…", "Delete…"]
        _until(lambda: window.tiles.count() == 1)
        assert not store.visible("library", token, resource)
    finally:
        window.close()
        server.shutdown()
        thread.join()
        server.server_close()
    assert not copy.exists()
