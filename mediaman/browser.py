"""Browse a remote MediaMan library and open read-only local copies with PySide6."""

import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

import click
from PySide6.QtCore import QEvent, QSettings, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem, QMenu, QMessageBox,
    QPushButton, QSplitter, QStackedWidget, QStyle, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from . import credentials
from .client import (
    AccessDenied, delete_resource, download_resource, library_changed, read_catalog,
    read_thumbnail, server_origin,
)
from .metadata import kind, properties_label, size_label
from .qt import watch_future

_PREVIEW_SIZE = QSize(160, 108)
_PREVIEW_WORKERS = 3


def _tooltip(resource):
    """Escape catalog text before presenting it as a rich Qt tooltip."""
    fields = [
        ("Type", resource["media_type"]), ("Size", size_label(resource["size"])),
        ("Modified", resource["last_modified"]), ("Creator", resource["creator"]),
        ("Description", resource["description"]), ("ID", resource["id"]),
    ]
    lines = [f"<b>{escape(resource['path'])}</b>"]
    if properties := properties_label(resource):
        lines.append(escape(properties))
    lines.extend(f"<b>{label}</b> {escape(str(value))}" for label, value in fields if value)
    return "<qt>" + "<br>".join(lines) + "</qt>"


def _filename(resource):
    """Keep a server-supplied filename inside the chosen local directory."""
    name = resource["filename"]
    if not name or name in (".", "..") or "/" in name or "\\" in name or not name.isprintable():
        raise ValueError("Invalid filename in the catalog.")
    return name


def _view_copy(download, resource):
    """Finish the download and remove write permission before handing it to a viewer."""
    directory = TemporaryDirectory(prefix="mediaman-", dir="/tmp")
    try:
        path = Path(directory.name) / _filename(resource)
        download(resource["id"], path)
        path.chmod(0o400)
        return directory, path
    except Exception:
        directory.cleanup()
        raise


class Browser(QDialog):
    """Display the current user's library while transfers and live updates run in workers."""

    def __init__(self, url, ca_file, token):
        """Build the sign-in page, folder tree and thumbnail grid."""
        super().__init__()
        self.ca_file = ca_file
        self.session_token = ""
        self.origin = ""
        self.settings = QSettings("MediaMan", "Browser")
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.updates = ThreadPoolExecutor(max_workers=1)
        self.thumbnails = ThreadPoolExecutor(max_workers=_PREVIEW_WORKERS)
        self.copies = []
        self.pending = {}
        self.revision = None
        self.refresh_request = None
        self.transfer = None
        self.containers = {}
        self.nodes = {}
        self.resources = {}
        self.setWindowTitle("MediaMan")
        self.resize(1080, 720)
        self.setMinimumSize(700, 460)
        layout = QVBoxLayout(self)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        self._login(url, token)
        self._library()
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.poll = QTimer(self)
        self.poll.setInterval(500)
        self.poll.timeout.connect(self._watch_library)
        self.finished.connect(self._close)

    def _login(self, url, token):
        page = QWidget()
        form = QFormLayout(page)
        form.setFormAlignment(Qt.AlignCenter)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.server = QLineEdit(url)
        self.server.setMinimumWidth(360)
        self.password = QLineEdit(token)
        self.password.setEchoMode(QLineEdit.Password)
        self.remember = QCheckBox("Save in GNOME Keyring")
        form.addRow("Server", self.server)
        form.addRow("Access token", self.password)
        if sys.platform == "linux":
            form.addRow(self.remember)
            unlock = QPushButton("Unlock & connect")
            unlock.clicked.connect(partial(self._connect, True))
            forget = QPushButton("Forget token")
            forget.clicked.connect(self._forget)
            form.addRow(unlock, forget)
        connect = QPushButton("Connect")
        connect.setDefault(True)
        connect.clicked.connect(self._connect)
        form.addRow(connect)
        self.pages.addWidget(page)

    def _library(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        bar = QHBoxLayout()
        self.up = QPushButton("Up")
        self.up.clicked.connect(self._up)
        bar.addWidget(self.up)
        self.heading = QLabel()
        self.heading.setTextFormat(Qt.PlainText)
        self.heading.setWordWrap(True)
        bar.addWidget(self.heading, 1)
        self.identity = QLabel()
        self.identity.setTextFormat(Qt.PlainText)
        bar.addWidget(self.identity)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._refresh)
        bar.addWidget(refresh)
        logout = QPushButton("Sign out")
        logout.clicked.connect(self._logout)
        bar.addWidget(logout)
        layout.addLayout(bar)

        panes = QSplitter()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("Containers and folders")
        self.tree.currentItemChanged.connect(self._browse)
        panes.addWidget(self.tree)
        self.tiles = QListWidget()
        self.tiles.setViewMode(QListView.IconMode)
        self.tiles.setMovement(QListView.Static)
        self.tiles.setResizeMode(QListView.Adjust)
        self.tiles.setIconSize(_PREVIEW_SIZE)
        self.tiles.setGridSize(QSize(188, 154))
        self.tiles.setTextElideMode(Qt.ElideMiddle)
        self.tiles.setUniformItemSizes(True)
        self.tiles.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.tiles.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tiles.customContextMenuRequested.connect(self._menu)
        self.tiles.itemDoubleClicked.connect(self._open)
        self.tiles.verticalScrollBar().valueChanged.connect(self._load_thumbnails)
        self.tiles.viewport().installEventFilter(self)
        panes.addWidget(self.tiles)
        panes.setSizes([230, 830])
        panes.setStretchFactor(1, 1)
        layout.addWidget(panes)
        self.pages.addWidget(page)
        for key in ("Backspace", "Alt+Up"):
            QShortcut(QKeySequence(key), page, self._up)
        for key in ("Return", "Enter"):
            QShortcut(QKeySequence(key), self.tiles, lambda: self._open(self.tiles.currentItem()),
                      context=Qt.WidgetShortcut)

    def eventFilter(self, watched, event):
        """Request thumbnails for newly exposed rows after the icon grid reflows."""
        if watched is self.tiles.viewport() and event.type() == QEvent.Resize:
            QTimer.singleShot(0, self._load_thumbnails)
        return super().eventFilter(watched, event)

    def _connect(self, unlock=False):
        url = self.server.text().strip()
        entered = self.password.text().strip()
        save = self.remember.isChecked() and not unlock
        if not unlock and not entered:
            self.status.setText("Enter your user token.")
            return

        def connect():
            origin = server_origin(url, require_tls=True)
            token = credentials.read_token(origin) if unlock else entered
            catalog = read_catalog(origin, token, ca_file=self.ca_file, require_tls=True, include_revision=True)
            if save:
                credentials.store_token(origin, token)
            return origin, token, catalog

        def connected(result):
            self.origin, self.session_token, catalog = result
            self.password.clear()
            self.remember.setChecked(False)
            self.identity.setText(catalog["username"] or "Application token")
            self.pages.setCurrentIndex(1)
            self._show_catalog(catalog)
            self.poll.start()

        self._sign_in_task(connect, connected, "Connecting…")

    def _forget(self):
        try:
            url = server_origin(self.server.text().strip(), require_tls=True)
        except click.ClickException as error:
            self.status.setText(error.format_message())
            return
        if QMessageBox.question(self, "Forget token", f"Remove the saved token for {url}?",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self._sign_in_task(partial(credentials.forget_token, url),
                               lambda _: self.status.setText("Saved token removed."), "Removing token…")

    def _sign_in_task(self, task, complete, message):
        self.pages.setEnabled(False)
        self.status.setText(message)

        def done(result):
            self.pages.setEnabled(True)
            self.status.clear()
            complete(result)

        def failed(error):
            self.pages.setEnabled(True)
            self.status.setText(str(error))

        watch_future(self, self.worker.submit(task), done, failed)

    def _watch_library(self):
        """Long-poll on a separate worker so browsing and downloads stay responsive."""
        if self.revision and self.refresh_request is None:
            self._refresh(wait=True)

    def _refresh(self, wait=False):
        # An explicit refresh supersedes an outstanding long poll.
        origin, token, revision = self.origin, self.session_token, self.revision
        if not token:
            return

        def read():
            if wait and not library_changed(origin, token, revision, ca_file=self.ca_file):
                return None
            return read_catalog(origin, token, ca_file=self.ca_file, require_tls=True, include_revision=True)

        future = (self.updates if wait else self.worker).submit(read)
        self.refresh_request = future

        def done(catalog):
            if self.refresh_request is future:
                self.refresh_request = None
                if catalog:
                    self._show_catalog(catalog)

        def failed(error):
            if self.refresh_request is future:
                self.refresh_request = None
                if isinstance(error, AccessDenied):
                    self._logout()
                if not wait or isinstance(error, AccessDenied):
                    self.status.setText(str(error))

        watch_future(self, future, done, failed)

    def _show_catalog(self, catalog):
        """Restore the current folder, expanded branches and scroll position on refresh."""
        self.revision = catalog.get("revision")
        containers = catalog["containers"]
        if self.nodes and containers == self.containers:
            return
        current = self.tree.currentItem()
        location = current.data(0, Qt.UserRole) if current else ""
        expanded = {path for path, node in self.nodes.items() if node.isExpanded()}
        scroll = self.tiles.verticalScrollBar().value()
        self.tree.clear()
        self.containers = containers
        self.resources = defaultdict(list)
        root = QTreeWidgetItem(self.tree, ["All containers"])
        self.nodes = {"": root}
        for name, info in sorted(containers.items()):
            self.nodes[name] = QTreeWidgetItem(root, [name])
            for folder in sorted(info["folders"]):
                path = f"{name}/{folder}"
                parent, _, label = path.rpartition("/")
                self.nodes[path] = QTreeWidgetItem(self.nodes[parent], [label])
            for resource in info["resources"]:
                self.resources[resource["path"].rpartition("/")[0]].append(resource)
        for path, node in self.nodes.items():
            node.setData(0, Qt.UserRole, path)
            node.setExpanded(not path or path in expanded)
            if path:
                node.setToolTip(0, self._folder_tip(path))
        self.tree.setCurrentItem(self.nodes.get(location, root))
        if location in self.nodes:
            self.tiles.doItemsLayout()
            self.tiles.verticalScrollBar().setValue(scroll)

    def _folder_tip(self, path):
        folders = self.nodes[path].childCount()
        files = len(self.resources[path])
        return (f"<qt><b>{escape(path)}</b><br>{folders} folder{'s' if folders != 1 else ''}"
                f" · {files} file{'s' if files != 1 else ''}</qt>")

    def _up(self):
        node = self.tree.currentItem()
        if node and node.parent():
            self.tree.setCurrentItem(node.parent())

    def _browse(self, node, previous):
        self._clear_tiles()
        if not node:
            return
        path = node.data(0, Qt.UserRole)
        self.heading.setText(path or "All containers")
        self.up.setEnabled(bool(path))
        self.tree.scrollToItem(node)
        for index in range(node.childCount()):
            child = node.child(index)
            folder = child.data(0, Qt.UserRole)
            icon = QStyle.SP_DirIcon if path else QStyle.SP_DriveNetIcon
            tile = QListWidgetItem(self.style().standardIcon(icon), child.text(0))
            tile.setData(Qt.UserRole, folder)
            tile.setToolTip(self._folder_tip(folder))
            self.tiles.addItem(tile)
        for resource in self.resources[path]:
            category = kind(resource["media_type"])
            icon = QIcon.fromTheme(f"{category}-x-generic", self.style().standardIcon(QStyle.SP_FileIcon))
            tile = QListWidgetItem(icon, resource["filename"])
            tile.setData(Qt.UserRole, resource)
            tile.setToolTip(_tooltip(resource))
            self.tiles.addItem(tile)
        if not self.transfer:
            self.status.setText("" if self.tiles.count() else
                                "This container is empty." if path else "No accessible containers.")
        self.tiles.scrollToTop()
        QTimer.singleShot(0, self._load_thumbnails)

    def _clear_tiles(self):
        for future in self.pending:
            future.cancel()
        self.pending.clear()
        self.tiles.clear()

    def _load_thumbnails(self):
        """Fetch visible images and video stills only, leaving icons for unavailable previews."""
        if not self.session_token or len(self.pending) >= _PREVIEW_WORKERS:
            return
        viewport = self.tiles.viewport().rect()
        for index in range(self.tiles.count()):
            tile = self.tiles.item(index)
            if not self.tiles.visualItemRect(tile).intersects(viewport):
                continue
            resource = tile.data(Qt.UserRole)
            if (isinstance(resource, str) or tile.data(Qt.UserRole + 1)
                    or kind(resource["media_type"]) not in ("image", "video")):
                continue
            tile.setData(Qt.UserRole + 1, True)
            future = self.thumbnails.submit(read_thumbnail, self.origin, self.session_token,
                                            resource["id"], ca_file=self.ca_file)
            self.pending[future] = tile
            watch_future(self, future, partial(self._thumbnail, future),
                         lambda error, request=future: self._thumbnail(request, None))
            if len(self.pending) >= _PREVIEW_WORKERS:
                break

    def _thumbnail(self, future, data):
        tile = self.pending.pop(future, None)
        if tile is None:
            return
        pixmap = QPixmap()
        if data and pixmap.loadFromData(data, "JPEG"):
            tile.setIcon(QIcon(pixmap.scaled(_PREVIEW_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation)))
        self._load_thumbnails()

    def _open(self, tile):
        if tile is None:
            return
        item = tile.data(Qt.UserRole)
        if isinstance(item, str):
            self.tree.setCurrentItem(self.nodes[item])
        elif not self.transfer:
            self._start_transfer(partial(_view_copy, self._download(), item), self._view, "Opening…")

    def _view(self, result):
        directory, path = result
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.copies.append(directory)
            self.status.setText(f"Opened read-only copy of {path.name}")
        else:
            directory.cleanup()
            self.status.setText(f"Could not open {path.name} with a desktop application.")

    def _menu(self, position):
        tile = self.tiles.itemAt(position)
        if tile is None or self.transfer:
            return
        resource = tile.data(Qt.UserRole)
        if isinstance(resource, str):
            return
        self.tiles.setCurrentItem(tile)
        menu = QMenu(self)
        download = menu.addAction("Download…")
        delete = None
        container = resource["path"].partition("/")[0]
        if self.containers[container].get("manage"):
            delete = menu.addAction("Delete…")
        selected = menu.exec(self.tiles.viewport().mapToGlobal(position))
        menu.deleteLater()
        if selected is download:
            self._save(resource)
        elif selected is not None and selected is delete:
            self._delete(resource)

    def _download(self):
        """Capture the current credentials before passing a transfer to a worker."""
        return partial(download_resource, self.origin, self.session_token, ca_file=self.ca_file)

    def _save(self, resource):
        try:
            name = _filename(resource)
        except ValueError as error:
            self.status.setText(str(error))
            return
        directory = Path(self.settings.value("downloadDirectory", str(Path.home())))
        if not directory.is_dir():
            directory = Path.home()
        destination, _ = QFileDialog.getSaveFileName(self, "Download file", str(directory / name))
        if not destination:
            return
        target = Path(destination)

        def saved(_):
            self.settings.setValue("downloadDirectory", str(target.parent))
            self.settings.sync()
            self.status.setText(f"Saved {target}")

        self._start_transfer(partial(self._download(), resource["id"], target), saved, "Downloading…")

    def _delete(self, resource):
        prompt = QMessageBox(self)
        prompt.setWindowTitle("Delete file")
        prompt.setTextFormat(Qt.PlainText)
        prompt.setText(f"Delete {resource['path']} from the server?")
        prompt.setInformativeText(f"ID {resource['id']}")
        prompt.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        prompt.setDefaultButton(QMessageBox.No)
        if prompt.exec() != QMessageBox.Yes:
            return

        def deleted(_):
            self.status.setText(f"Deleted {resource['filename']}")
            self._refresh()

        task = partial(delete_resource, self.origin, self.session_token, resource["id"], ca_file=self.ca_file)
        self._start_transfer(task, deleted, "Deleting…")

    def _start_transfer(self, task, complete, message):
        self.status.setText(message)
        future = self.worker.submit(task)
        self.transfer = future

        def done(result):
            if self.transfer is future:
                self.transfer = None
                complete(result)

        def failed(error):
            if self.transfer is future:
                self.transfer = None
                if isinstance(error, AccessDenied):
                    self._logout()
                self.status.setText(str(error))

        watch_future(self, future, done, failed)

    def _logout(self):
        self.poll.stop()
        self.session_token = ""
        self.refresh_request = None
        self.transfer = None
        self.revision = None
        self.tree.clear()
        self.nodes.clear()
        self.resources.clear()
        self.containers = {}
        self._clear_tiles()
        for directory in self.copies:
            directory.cleanup()
        self.copies.clear()
        self.status.clear()
        self.pages.setCurrentIndex(0)

    def _close(self):
        self._logout()
        for pool in (self.worker, self.updates, self.thumbnails):
            pool.shutdown(wait=False, cancel_futures=True)


def launch(url, ca_file, token):
    """Open the desktop library with an optional private CA and prefilled user token."""
    app = QApplication.instance() or QApplication([])
    window = Browser(url, ca_file, token)
    window.exec()
