"""PySide6 resource and upload destination pickers for MediaMan clients."""

from concurrent.futures import ThreadPoolExecutor

import click
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QFormLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSplitter, QStackedWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from . import credentials
from .client import read_catalog, read_thumbnail, server_origin
from .metadata import kind, properties_label, size_label
from .store import _media_type, _validate_folder


class Picker(QDialog):
    """Select ordered inputs or one writable destination without exposing the session token."""

    def __init__(self, url, ca_file, mode, category, extensions, limit, filename, location):
        """Set up sign-in, a folder tree, and a preview of the current file."""
        super().__init__()
        self.output = mode == "output"
        self.category = category
        self.extensions = tuple(ext.lower() for ext in extensions)
        self.limit = limit
        self.location = location
        self.ca_file = ca_file
        self.result = None
        self.token = ""
        self.selected = {}
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.preview_request = None
        self.setWindowTitle("Choose destination · MediaMan" if self.output else "Select input · MediaMan")
        self.resize(940, 610)
        layout = QVBoxLayout(self)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        self._login(url)
        self._library(filename)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        layout.addWidget(cancel, alignment=Qt.AlignRight)

    def _login(self, url):
        page = QWidget()
        form = QFormLayout(page)
        form.setFormAlignment(Qt.AlignCenter)
        self.server = QLineEdit(url)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        form.addRow("Server", self.server)
        form.addRow("User token", self.password)
        form.addRow(QLabel("New tokens are verified and saved in GNOME Keyring."))
        connect = QPushButton("Connect and save")
        connect.clicked.connect(lambda: self.connect_library(True))
        unlock = QPushButton("Unlock & connect")
        unlock.clicked.connect(lambda: self.connect_library(False))
        form.addRow(unlock, connect)
        self.pages.addWidget(page)

    def _library(self, filename):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.heading = QLabel()
        layout.addWidget(self.heading)
        panes = QSplitter()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("Containers and folders")
        self.tree.currentItemChanged.connect(self._browse)
        panes.addWidget(self.tree)
        self.files = QListWidget()
        self.files.currentItemChanged.connect(self._preview)
        panes.addWidget(self.files)
        details = QWidget()
        side = QVBoxLayout(details)
        self.image = QLabel("Select a file to preview")
        self.image.setAlignment(Qt.AlignCenter)
        self.image.setMinimumSize(260, 200)
        side.addWidget(self.image, 1)
        self.description = QLabel()
        self.description.setTextFormat(Qt.PlainText)
        self.description.setWordWrap(True)
        side.addWidget(self.description)
        panes.addWidget(details)
        panes.setSizes([220, 340, 330])
        layout.addWidget(panes, 1)
        self.confirm = QPushButton("Choose destination" if self.output else "Use selected")
        self.confirm.clicked.connect(self.confirm_selection)
        self.confirm.setEnabled(False)
        if self.output:
            form = QFormLayout()
            self.folder = QLineEdit()
            self.folder.setPlaceholderText("Container root")
            self.filename = QLineEdit(filename)
            self.required_suffix = ".mp4" if filename.lower().endswith(".mp4") else ""
            self.filename.setPlaceholderText("Filename with extension")
            form.addRow("Folder", self.folder)
            form.addRow("Filename", self.filename)
            layout.addLayout(form)
        else:
            self.files.itemChanged.connect(self._select)
            self.files.itemDoubleClicked.connect(self._choose_file)
            self.summary = QLabel()
            self.summary.setTextFormat(Qt.PlainText)
            self.summary.setWordWrap(True)
            layout.addWidget(self.summary)
        layout.addWidget(self.confirm, alignment=Qt.AlignRight)
        self.pages.addWidget(page)

    def _watch(self, future, complete, failed):
        """Poll the future on the Qt thread, discarding callbacks after the dialog closes."""
        timer = QTimer(self)

        def poll():
            if not future.done():
                return
            timer.stop()
            timer.deleteLater()
            if future.cancelled():
                return
            try:
                result = future.result()
            except (click.ClickException, ValueError, KeyError, TypeError, OSError) as error:
                failed(str(error))
            else:
                complete(result)
        timer.timeout.connect(poll)
        timer.start(50)

    def connect_library(self, save):
        """Authenticate with a saved token or verify and save a newly entered token."""
        url = self.server.text().strip()
        entered = self.password.text().strip()
        if save and not entered:
            self.status.setText("Enter a user token or unlock a saved token.")
            return
        self.pages.setEnabled(False)
        self.status.setText("Connecting to MediaMan…")

        def read():
            origin = server_origin(url, require_tls=True)
            token = entered if save else credentials.read_token(origin)
            catalog = read_catalog(origin, token, ca_file=self.ca_file, require_tls=True)
            if save:
                credentials.store_token(origin, token)
            return origin, token, catalog

        def connected(result):
            self.origin, self.token, catalog = result
            self.password.clear()
            self.pages.setEnabled(True)
            self.show_catalog(catalog)

        def failed(message):
            self.pages.setEnabled(True)
            self.status.setText(message)

        self._watch(self.pool.submit(read), connected, failed)

    def show_catalog(self, catalog):
        """Populate the tree, omitting read-only containers for an output selection."""
        self.pages.setCurrentIndex(1)
        self.heading.setTextFormat(Qt.PlainText)
        self.heading.setText(f"{self.origin}   ·   {catalog['username'] or 'Library'}")
        self.status.clear()
        self.tree.clear()
        self.selected.clear()
        self.resources = {}
        nodes = {}
        for name, info in sorted(catalog["containers"].items()):
            if self.output and not info["upload"]:
                continue
            nodes[name] = QTreeWidgetItem(self.tree, [name])
            for folder in sorted(info["folders"]):
                path = f"{name}/{folder}"
                parent, _, label = path.rpartition("/")
                nodes[path] = QTreeWidgetItem(nodes[parent], [label])
            for item in info["resources"]:
                if not self.output and (
                    (self.category and kind(item["media_type"]) != self.category)
                    or (self.extensions and not item["filename"].lower().endswith(self.extensions))
                ):
                    continue
                self.resources.setdefault(item["path"].rpartition("/")[0], []).append(item)
        for path, node in nodes.items():
            node.setData(0, Qt.UserRole, path)
        if nodes:
            self.tree.setCurrentItem(nodes.get(self.location, self.tree.topLevelItem(0)))
        else:
            self.status.setText("No writable containers." if self.output else "No accessible containers.")

    def _browse(self, node, previous):
        self.files.clear()
        if not node:
            self.confirm.setEnabled(False)
            return
        path = node.data(0, Qt.UserRole)
        if self.output:
            self.folder.setText(path.partition("/")[2])
            self.confirm.setEnabled(True)
        for resource in self.resources.get(path, []):
            item = QListWidgetItem(resource["filename"])
            item.setData(Qt.UserRole, resource)
            if not self.output:
                item.setCheckState(Qt.Checked if resource["id"] in self.selected else Qt.Unchecked)
            self.files.addItem(item)
        self.status.setText("" if self.files.count() else "No matching files in this folder.")
        if not self.output:
            self._summary()

    def _select(self, item):
        resource = item.data(Qt.UserRole)
        key = resource["id"]
        if item.checkState() == Qt.Unchecked:
            self.selected.pop(key, None)
        elif self.limit == 1:
            self.selected.clear()
            self.selected[key] = resource
            for index in range(self.files.count()):
                other = self.files.item(index)
                if other is not item:
                    other.setCheckState(Qt.Unchecked)
        elif len(self.selected) < self.limit:
            self.selected[key] = resource
        else:
            item.setCheckState(Qt.Unchecked)
            self.status.setText(f"Select at most {self.limit} files.")
        self._summary()

    def _choose_file(self, item):
        """Allow a double-click to select and confirm a single input."""
        item.setCheckState(Qt.Checked)
        if self.limit == 1:
            self.confirm_selection()

    def _summary(self):
        names = [item["filename"] for item in self.selected.values()]
        self.summary.setText(", ".join(names) or f"Check up to {self.limit} file(s) in the order to use them.")
        self.confirm.setEnabled(bool(names))

    def _preview(self, item, previous):
        if self.preview_request:
            self.preview_request.cancel()
        self.image.setText("Select a file to preview")
        self.description.clear()
        if not item:
            return
        resource = item.data(Qt.UserRole)
        lines = (resource["filename"], size_label(resource["size"]), properties_label(resource),
                 resource.get("description", ""))
        self.description.setText("\n".join(filter(None, lines)))
        if kind(resource["media_type"]) not in ("image", "video"):
            self.image.setText("Preview unavailable")
            return
        self.image.setText("Loading preview…")
        future = self.pool.submit(read_thumbnail, self.origin, self.token, resource["id"], ca_file=self.ca_file)
        self.preview_request = future

        def loaded(data):
            if self.preview_request is not future:
                return
            pixmap = QPixmap()
            if pixmap.loadFromData(data, "JPEG"):
                self.image.setPixmap(pixmap.scaled(self.image.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                self.image.setText("Preview unavailable")

        def failed(message):
            if self.preview_request is future:
                self.image.setText("Preview unavailable")
                self.image.setToolTip(message)

        self._watch(future, loaded, failed)

    def confirm_selection(self):
        """Return the chosen references, including the filename requested for a new upload."""
        result = {"server": self.origin}
        if self.output:
            folder = self.folder.text()
            filename = self.filename.text()
            try:
                _validate_folder(folder)
                _media_type(filename)
                if not filename.strip():
                    raise ValueError("Enter a filename.")
                if self.required_suffix and not filename.lower().endswith(self.required_suffix):
                    raise ValueError("Choose an MP4 filename.")
            except ValueError as error:
                self.status.setText(str(error))
                return
            container = self.tree.currentItem().data(0, Qt.UserRole).partition("/")[0]
            result.update(container=container, folder=folder, filename=filename)
        else:
            result["resources"] = [{"id": item["id"], "filename": item["filename"]}
                                   for item in self.selected.values()]
        self.result = result
        self.accept()


def choose(url, ca_file, mode, category, extensions, limit, filename, location):
    """Run a standalone picker, returning None if the user cancels."""
    app = QApplication.instance() or QApplication([])
    picker = Picker(url, ca_file, mode, category, extensions, limit, filename, location)
    try:
        picker.exec()
        return picker.result
    finally:
        picker.pool.shutdown(wait=False, cancel_futures=True)
