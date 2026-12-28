"""Test the optional PySide6 picker with a local catalog and no desktop credentials."""

import time

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication

from mediaman import picker


@pytest.fixture
def application(monkeypatch):
    """Create an offscreen Qt application for the picker."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("mode", ["input", "output"])
def test_selection(application, monkeypatch, mode):
    """Keep check order, show previews, and restrict destinations to writable containers."""
    files = [
        {"id": name, "filename": name, "path": "library/scenes/" + name, "size": 123,
         "media_type": "video/mp4" if name.endswith(".mp4") else "image/png"}
        for name in ("a.png", "b.png", "video.mp4")
    ]
    catalog = {"username": "alice", "containers": {
        "library": {"folders": ["scenes"], "resources": files, "upload": True},
        "readonly": {"folders": [], "resources": [], "upload": False},
    }}
    monkeypatch.setattr(picker.credentials, "read_token", lambda server: "test-token")
    monkeypatch.setattr(picker, "read_catalog", lambda *args, **kwargs: catalog)
    from PySide6.QtCore import QBuffer, QIODevice
    image = QPixmap(64, 48)
    image.fill(Qt.blue)
    stream = QBuffer()
    stream.open(QIODevice.WriteOnly)
    image.save(stream, "JPEG")
    data = bytes(stream.data())
    monkeypatch.setattr(picker, "read_thumbnail", lambda *args, **kwargs: data)
    window = picker.Picker("https://media.example", None, mode, "image", (".png",), 2,
                           "clip.mp4", "library/scenes")
    try:
        window.show()
        window.connect_library(False)
        deadline = time.monotonic() + 3
        while not window.files.count() and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        assert window.files.count() == (2 if mode == "input" else 3)
        window.files.setCurrentRow(window.files.count() - 1)
        while window.image.pixmap().isNull() and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.01)
        assert not window.image.pixmap().isNull()
        if mode == "input":
            for index in (1, 0):
                window.files.item(index).setCheckState(Qt.Checked)
            window.confirm_selection()
            assert [item["id"] for item in window.result["resources"]] == ["b.png", "a.png"]
        else:
            assert window.tree.topLevelItemCount() == 1
            window.folder.setText("../invalid")
            window.confirm_selection()
            assert window.result is None
            window.folder.setText("new/folder")
            window.confirm_selection()
            assert window.result["folder"] == "new/folder"
            assert window.result["container"] == "library"
        assert "test-token" not in str(window.result)
    finally:
        window.close()
        window.pool.shutdown(wait=True)
